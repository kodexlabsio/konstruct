# The ontology

The ontology is a model of the business that Konstruct derives from the data stack: the business
objects (entities), what is measured about them (measures) and how they relate. Each fact says where
it comes from and how far to trust it, and the build checks the whole against a set of rules. Use it
to reason in terms of customers, orders and revenue, and to give an agent the shape of the business
before it writes a query.

Most of the ontology is read from the code and the tests. [Business definitions](definitions.md)
add what code cannot say. Every build writes it to `konstruct-out/ontology.yml`. In `graph.html`,
the [World page](viewer.md#the-world-map) draws it as a map: each entity with its metrics, each
relationship with its cardinality, and each fact marked with how far it is trusted.

## See the ontology

```text
$ konstruct ontology
Ontology: 3 entities, 2 measures, 2 relationships and no rule violations.

Entities (3)
  customer  key customer_id  customers, stg_customers  declared  term 'Customer'
  order     key order_id     orders, stg_orders        declared
  payment   key payment_id   stg_payments              declared

Measures (2)
  Customer lifetime value  approved  verified  Priya Shah (Head of Finance), one row per customer
    customer_ltv.lifetime_value        = SUM(raw_payments.amount / 100)  verified 3/3
    customers.customer_lifetime_value  = SUM(raw_payments.amount / 100)  verified 2/2
  Order amount  approved  verified  Priya Shah (Head of Finance), one row per order
    orders.amount  = SUM(raw_payments.amount / 100)  verified 2/2

Relationships (2)
  order → customer  many-to-one  orders.customer_id = customers.customer_id   declared  tested
  payment → order   many-to-one  stg_payments.order_id = stg_orders.order_id  inferred
```

| Option | Effect |
|--------|--------|
| `--format yaml` | Print the contents of `ontology.yml` |
| `--json` | Print structured output |
| `--strict` | Exit with status 1 when a rule is broken |

## What it contains

| Part | What it is | Where it comes from |
|------|------------|---------------------|
| **Entities** | A kind of business object, such as a customer, with its key column and the relations that hold one row per instance | A tested or enforced key, a term of kind `entity`, or a measure's grain (see [How entities are found](#how-entities-are-found)) |
| **Measures** | A number computed about entities, with each bound column's formula | A term of kind `measure`, a metric of an [Apache Ossie model](ossie.md), or a term bound to a computed column (see [How measures are found](#how-measures-are-found)) |
| **Relationships** | How two entities connect, such as an order belonging to a customer, with the join columns and cardinality | A dbt `relationships` test, an Ossie relationship, or a join in SQL (see [How relationships are found](#how-relationships-are-found)) |
| **Provenance and trust** | For each measure column: its sources, whether its formula reaches source, its verified edges and its usage. For each measure: its status, owner and approval date | The lineage, [`konstruct verify`](verify.md), [usage](usage.md) and the definition |
| **Concepts** | The hierarchy of business terms, so *net revenue* is a kind of *revenue* and *revenue* a kind of *measure* | Each term's `broader` terms, in `definitions.yml` or a SKOS or OWL [vocabulary](definitions.md#vocabularies) |
| **Rules** | What the build holds the ontology to | See [Rules](#rules) |

`ontology.yml` is refreshed by `konstruct verify`. Its order is fixed, so it diffs cleanly in
version control.

## Confidence

Every entity, measure and relationship carries a `confidence`: the strongest level its evidence
supports, and never more. Its `evidence` lists what supports it.

| Confidence | Means |
|------------|-------|
| `verified` | [`konstruct verify`](verify.md) checked it against the warehouse's data |
| `declared` | A person stated it |
| `inferred` | Konstruct read it from the code alone |

What each level requires:

| Confidence | Entity | Relationship | Measure |
|------------|--------|--------------|---------|
| `verified` | Every one of its key columns is unique and never null | Every value of the referring column is found in the key, and the key is unique | It is declared, its columns compute it one way, and every lineage edge from them to source is confirmed |
| `declared` | Every one of its keys has a `unique` test, a primary key something enforces, an Ossie primary key or a term in `definitions.yml` | A dbt `relationships` test or an Ossie relationship | A term in `definitions.yml`, a vocabulary or an Ossie model |
| `inferred` | A key that only a grain or an ontology pack's binding shows | A join in SQL, or an ontology pack | An ontology pack's term, whatever its lineage |

- An entity is only as trusted as its least trusted key. One key from a pack makes it inferred.
  Verify confirming some of its keys but not the others leaves it declared, with evidence naming the
  keys it did not check.
- Lineage confirms a measure's SQL. It does not confirm a pack's binding by table names or an Ossie
  metric's own expression, so neither becomes verified.
- A one-to-one relationship whose referring column verify finds repeated is verified as
  many-to-one.

### When a check fails

- A failed check never raises a confidence. The entity or relationship keeps the confidence its
  other evidence gives, `check` is `failed`, and the text output shows `check failed` beside it.
- A key verify finds repeated loses the cardinality it gave. A relationship to it has its
  cardinality left out and its `check` failed.
- A relationship claimed one-to-one whose referring column repeats becomes many-to-one. That does not
  fail it.

## Entities, metrics and relationships

Three commands, and the MCP tools of the same names, work through the ontology one question at a
time. Every fact they give keeps its confidence and evidence. Each takes `--json`.

| Command | Answers |
|---------|---------|
| `konstruct entity <name>` | What one entity is and what it connects to |
| `konstruct relate <from> <to>` | How two entities connect, with the SQL joins |
| `konstruct metric [<name>]` | Which metrics exist, and how one is defined |

### Look up an entity

`konstruct entity <name>` gives:

- its key, and the relations holding one row per instance;
- its confidence and evidence;
- its properties: the other columns of those relations, gathered by name across them, with their
  types, descriptions and business terms, and, for a referring column, the entity it refers to;
- the relationships it takes part in;
- the metrics whose grain it is.

It exits with status 3 when no entity has that name.

### Connect two entities

```text
$ konstruct relate customer payment
How customer → payment (2 relationships)

  cardinality  one-to-many
  confidence   inferred
  One customer can match several payment rows: aggregate them before joining.

Path (2)
  customer → order  one-to-many  orders.customer_id = customers.customer_id   declared
  order → payment   one-to-many  stg_payments.order_id = stg_orders.order_id  inferred

Join
  FROM jaffle_shop.main.customers AS customers
  JOIN jaffle_shop.main.orders AS orders ON orders.customer_id = customers.customer_id
  JOIN jaffle_shop.main.stg_orders AS stg_orders ON stg_orders.order_id = orders.order_id
  JOIN jaffle_shop.main.stg_payments AS stg_payments ON stg_payments.order_id = stg_orders.order_id
```

`konstruct relate` gives:

- the path: each relationship walked, with its cardinality in that direction, its columns, its
  confidence and its check;
- the cardinality of the whole path. `one-to-many` means one row of the first can match several of
  the second, so aggregate before joining;
- the path's confidence: the weakest of its relationships. A path through an inferred join is
  inferred however many verified ones it also crosses;
- its `check`: `failed` when verify contradicted a relationship on the way. The text output says the
  path can then lose or repeat rows;
- the SQL joins that follow it, over the warehouse's relation names.

It exits with status 3 when either name is no entity or table, or no relationship connects them.
`konstruct path` then shows how their relations connect in the lineage.

#### Join tables with no entity

A name can also be a table that no entity holds. Then `relate` joins over declared foreign keys
alone:

- the keys the warehouse declares (DuckDB and Postgres) and the project's `relationships` tests;
- the fewest of them from one table to the other, walked either way;
- each step with its columns, `declared` confidence and, for a warehouse key, its cardinality
  (many-to-one from the table that refers);
- SQL joins on every column of a key of several columns.

Either name may be a table or an entity. The same search is tried for two entities that no
relationship connects. `found` is false when no chain of keys joins them.

### List metrics

`konstruct metric` lists every metric. `-n N` shows at most N, with the number found.
`konstruct metric <name>` gives the metrics that a name, a synonym or a column holding one finds.
Like `konstruct define` and `konstruct entity`, it exits with status 3 when a name finds nothing.

Each metric shows:

- its definition, formula and aggregation;
- whether it adds up across groups: a sum or a count does; an average, a distinct count or a measure
  its definition makes non-additive does not; for a price or a balance it cannot be said;
- its grain, required filters, unit, owner, status and source;
- its columns with their verified edges;
- its confidence and evidence.

A metric's grain and entity are `declared` (`grain_confidence`) only when its own definition states
the grain. Otherwise Konstruct read them from the relation that holds the metric, and the text output
says `inferred` beside the grain. A pack's grain is inferred, as it was written for the source
system's table.

A measure of a Looker view, a Power BI model or a plugin's semantic model names the exposure that
defines it (`exposure`), since one file can hold several views with a measure of the same name.

#### Where metrics come from

| Source | Confidence |
|--------|------------|
| The ontology's measures: `definitions.yml`, a vocabulary, an Ossie model | `declared`, or `verified` as above |
| An ontology pack's measures | `inferred` |
| dbt's semantic layer: each metric, with the aggregation, expression and model of the measure a simple metric names, its filters and its measure input's, and whether the measure is non-additive. A measure no metric names is not listed. Each metric is also a business term (see [dbt's semantic layer](definitions.md#dbts-semantic-layer)), listed here once | `declared` |
| The measures of Looker views and Power BI semantic models, with the warehouse columns each reads and, for Looker, its `filters` as required filters | `declared` |
| The measures a plugin's input gives an exposure, named for that input | `inferred` |
| Proposals, read from the code where nothing defines a metric (see [Proposed metrics](#proposed-metrics)) | `inferred` |

A formula is written as it is defined (an Ossie expression, a DAX measure, a LookML type over its
SQL) or composed from SQL. An aggregation SQL cannot state without more, such as a percentile, has no
formula. Konstruct never gives it a wrong one.

### Proposed metrics

Where nothing defines a metric, Konstruct proposes one from the code. A proposal is marked
`proposed`, has no status and no owner, and is never approved: the text output says `proposed` where
a defined metric shows its status.

On the example project built without its `definitions.yml`, Konstruct proposes the customer lifetime
value, the order amount and its parts by payment method, the number of orders per customer, the
payment amount, and the counts of customers, orders and payments. Each is `inferred`, with its
formula and grain.

See [How proposals are made](#how-proposals-are-made) for the full rules.

## Naming entities and measures

When a term leaves out `kind`, Konstruct infers it:

- a term bound only to entity keys is attached to that entity, without renaming it;
- a term bound to a computed column is a measure.

Set `kind` to choose:

| `kind` | Effect |
|--------|--------|
| `entity` | Gives the entity the term's name. The keys it binds become one entity (`stg_people.id` and `customers.customer_id` both under *customer*) |
| `measure` | Makes a measure |
| `term` | Keeps the term out of both |

```yaml
version: 1
terms:
  - name: Customer
    kind: entity
    definition: A person with an account, whether or not they have ordered.
    columns: [customers.customer_id]
  - name: Customer lifetime value
    kind: measure
    definition: Total value of every payment a customer has made, in Australian dollars.
    grain: one row per customer
    columns: [customers.customer_lifetime_value, customer_ltv.lifetime_value]
```

## Rules

A broken rule is a build warning, so `konstruct build --strict` fails on it.

| Rule | Requires |
|------|----------|
| `one-formula-per-measure` | Every column bound to a measure computes it the same way: the same sources, filters, joins and aggregation, compared as [`conflicts`](conflicts.md) does. A column derived from another bound column carries its definition and is not compared |
| `entity-keys-are-unique` | The key of an entity named in `definitions.yml` has a uniqueness test or is a primary key something enforces |
| `entity-names-are-distinct` | A term of kind `entity` does not take the name of an entity whose keys it does not bind. Bind those keys too, which makes them one entity, or choose another name |
| `bound-columns-exist` | Every column a business term names exists |
| `approved-terms-are-owned` | An approved term has an owner and an approval date |

A key whose only guarantee is a primary key nothing enforces (on Snowflake, say, or a dbt constraint
outside an enforced contract) breaks `entity-keys-are-unique`, so `konstruct build --strict` fails
where an earlier Konstruct passed. To fix it, add a `unique` test on the key, or enforce the
constraint (a dbt contract with `enforced: true` on a warehouse that enforces keys).

## Ontology packs

Konstruct ships 274 ontology packs, one for each source system teams commonly land in a warehouse.
A pack binds whenever the graph has its source's schema, so the entities, keys, measures and
relationships every user of that source shares come without a `definitions.yml`. Between them the
packs hold 1,860 entities, 2,704 measures and 2,093 relationships. [The pack list](ontology-packs.md)
gives each pack and what it holds.

The packs cover, among others:

| Area | Examples |
|------|----------|
| Billing and payments | Stripe, Chargebee, Recurly, Zuora |
| Commerce | Shopify, Etsy, ShipHero |
| CRM and sales | Salesforce, HubSpot, Pipedrive, Copper |
| Support | Zendesk, Intercom, Gorgias, Gladly |
| Engineering | Jira, GitHub, GitLab, Linear |
| Marketing and advertising | Google Ads, Facebook Ads, LinkedIn Ads, Klaviyo, Marketo, Mailchimp |
| Product analytics | Amplitude, Pendo, GA4 |
| Finance and HR | NetSuite, QuickBooks, Xero, Workday, BambooHR, Greenhouse |

### Choose the packs

Every pack can bind unless `konstruct.toml` lists the packs to use:

```toml
[ontologies]
packs = ["stripe", "shopify"]   # only these; [] binds none
```

To add or improve a pack, see [Contributing](../contributing.md).

### What a bound pack gives

- The pack's terms are bound to the schema as drafts named after the source
  (`Zendesk Support ticket`).
- Terms whose table or column the schema does not have are left out.
- A pack matched in several schemas names each term with the shortest part of each schema's name
  that tells them apart (`Stripe customer (prod.stripe)`).
- A pack's keys name entities but, untested, give no relationship cardinality.
- The project's own model of a source wins: a pack term is left out when a term in `definitions.yml`
  has its name or a synonym of it, or is bound to one of its columns.

See [How packs are made](#how-packs-are-made) and [How a schema matches a pack](#how-a-schema-matches-a-pack)
for the full rules.

## Use the ontology

| Interface | Use |
|-----------|-----|
| `konstruct ontology` | The summary [above](#see-the-ontology) |
| `ontology.yml` | Written by every build beside `graph.json`, and refreshed by `konstruct verify` |
| `konstruct entity`, `metric` and `relate` | One entity, the metrics, and how two entities connect (see [Entities, metrics and relationships](#entities-metrics-and-relationships)) |
| MCP `entity`, `metric` and `relate` | The same, for an agent to learn an entity, take a metric's approved definition or see a proposal for what it is, and join two entities along their relationships |
| `konstruct compile-metric` and MCP `compile_metric` | A metric by entities and properties, compiled to SQL that joins only along many-to-one relationships onto keys shown unique (see [Compiling metric queries](metric-queries.md)) |
| MCP `ontology` | The whole ontology, or with `name` one entity (by its name or its term's) or measure and the relationships that touch it. Case, spaces and underscores are not told apart, and a plural finds the singular |
| `impact` and `trace` | Each lists the business entities whose relations the walk reaches, with those relations. A change to `stg_payments.amount` touches customers, orders and payments |
| `describe` | Shows the entities a relation holds |
| Python | `Project.ontology()` returns an `Ontology` with `entities`, `measures`, `relationships`, `rules` and `violations`. `entity(name)` and `measure(name)` match names as the MCP tool does. `Project.entity(name)`, `Project.metric(name)` and `Project.relate(start, end)` give an `EntityDetail`, `Metrics` and a `Connection` |

## Details

### How entities are found

A column becomes the key of an entity in these cases:

- **A tested identifier.** A column named like an identifier (`customer_id`, `order_key`,
  `customer_uuid`, `CategoryId`, `id`, `uuid`) with a dbt `unique` test is the key of an entity
  named after it: `customer_id` is the key of *customer*.
- **A bare `id` or `uuid`** takes the relation's name: `stg_customers.id` gives *customer*, and
  `stg_stripe__payments.id` gives *payment*.
- **A single-column primary key**, whatever its name: a dbt `primary_key` constraint, a DuckDB or
  Postgres primary key, an Iceberg identifier field, or the primary key of a dataset in an
  [Apache Ossie model](ossie.md).
- **A term of kind `entity`** names an entity explicitly.
- **A measure's grain.** `one row per store`, or `one row per store per day`, makes an identifier
  named for that entity in the measure's relations its key.

The relations keyed by an entity's key hold one row per instance. A relation that does records the
entity in its `entities` attribute in `graph.json`, and can hold the keys of more than one. A bridge
table with a composite key names no entity.

These are not keys:

- a unique column that is not named as an identifier, such as `email`;
- one column of a composite key.

These `unique` tests do not make a key, since each can pass on a column that repeats:

- a test with a `where` config, such as `is_current` on a slowly changing dimension, which holds
  only on the rows it selects;
- a test with `severity: warn`, or an `error_if` threshold that lets rows fail;
- a test that is not dbt's own: one of another package (`lax.unique`), or one run by a `test_unique`
  macro of the project or a package that replaces dbt's;
- a test whose `fail_calc` counts its failures as anything but `count(*)`, or whose `limit` fetches
  no failing row;
- a test that `enabled: false` turns off, which dbt neither runs nor lists.

These primary keys are kept as inferred keys. They name the entity but show the column unique no
more than its name would, so they make no join safe:

- a dbt constraint outside an enforced contract;
- a primary key on Snowflake, BigQuery, Redshift, Databricks, Spark, Hive, Trino, Athena,
  ClickHouse (whose primary key is a sort key) or T-SQL (SQL Server, Synapse and Fabric);
- an Iceberg identifier field.

### How measures are found

- A term of kind `measure`, a metric from an Ossie model, or a term bound to computed columns is a
  measure.
- Each bound column carries its formula composed down to source columns (as
  [`explain`](explain.md) gives it), the sources it reaches, how many lineage edges on the way
  [`verify`](verify.md) confirmed, and its usage score when [usage](usage.md) is on.
- The measure's grain (`one row per customer`) links it to its entity.

### How relationships are found

- A dbt `relationships` test, a relationship in an Ossie model, or a join that matches one entity's
  column to another entity's key says that an order belongs to a customer.
- Each relationship has the columns that join the two (those a test names, if one does), whether a
  test vouches for it (`tested`), its cardinality, and the tests and joins that show it.
- The cardinality is many-to-one, or one-to-one when both columns are unique. It is left out
  (`cardinality unknown`) when nothing shows the key is unique.
- A `relationships` or `not_null` test vouches for nothing when it has a `where` config,
  `severity: warn` or an `error_if` threshold that lets rows fail, when it is not dbt's own, or when
  its `fail_calc` or `limit` lets it pass on failing rows, as for a key.

### How relate chooses a path

`relate` takes the path with, in order of preference:

1. the fewest relationships that verify found the data contradicting;
2. the fewest relationships;
3. the most trusted relationships.

When one relation holds one row per instance of two entities (orders keyed by both `order_id` and
`invoice_id`, each unique there by a test, an enforced primary key, or as verify confirmed):

- each of its rows is one of both, so a step between them along that row is one-to-one;
- the step is as trusted as the less trusted of those two key columns, joins nothing and counts as
  no relationship, whether it is the whole answer or a step in the middle;
- so a payment reaches its own order's invoice through the order's row, and never through the
  customer's latest invoice;
- a key column with no uniqueness guarantee there, such as a referring column a definition also
  lists, gives no such step;
- a key column verify found repeated gives a step whose check failed.

### How relate writes its joins

- Each join is on the columns of a relationship.
- A relation joined more than once gets an alias each time (`orders`, then `orders_2` when the path
  comes back to it).
- Where the next relationship starts from another relation holding the same entity, that relation is
  joined first, on the entity's key in both, and never on a column's name alone.
- That join is made only when the key is shown unique there, so it repeats no row. When it is not,
  `relate` gives the path without joins.

### How proposals are made

Konstruct proposes these columns as metrics:

- a column whose SQL aggregates with `SUM`, `COUNT` or `AVG`, through a `COALESCE`, cast or
  rounding;
- a column whose SQL takes `MAX` or `MIN` over a column named as a measure (`MAX(total_rooms)`),
  never one named for a date or time;
- a rate, a share or another ratio of such aggregates (`SUM(paid) * 1.0 / COUNT(*)`), which never
  adds up;
- a numeric column named as a measure (`amount`, `price`, `quantity`, `total`, `fee`, `mrr`, `refund`
  and the like) whose SQL holds one value per row, with no aggregate or window, in an entity's
  relation or computed in a model's SQL. Its lineage must reach no relation held at another entity's
  grain, since a value read from an order onto each of its payments is repeated and double counts
  when summed;
- a flag a model's SQL computes, one value per row: a `CASE` whose results are 0 and 1, or a column
  named `is_`, `has_` and the like;
- the count of each entity's instances by its key.

Konstruct does not propose:

- a column a business term, a dbt metric or a BI measure already reads;
- any other minimum or maximum (the latest date of a group), a median, a window or a row number;
- a date, or a dimension a relation is grouped by;
- a key, or a column described only in YAML.

A column that only passes another on is proposed where that column is computed, unless its relation
holds an entity.

A proposal's grain and name:

- In an entity's relation, the grain is that entity.
- In a relation with one grouping column named for an entity, the grain is that entity, and the
  name includes the relation: `lifetime value by customer (customer_value)`.
- In any other relation, the grain is what the relation is grouped by. A daily, monthly, cohort,
  territory or status roll-up is named with its relation: `revenue by order date (daily_revenue)`,
  with the grain `one row per order_date`.
- Any other proposal outside an entity's relation is named with its relation's name too.

### How packs are made

The packs are made from connector schemas published under permissive licences: Fivetran's dbt
packages, Singer and Meltano taps, and dlt's verified sources. A pack knows its source's tables as
those schemas name them (Fivetran's `ticket` and a Singer tap's `tickets`, say).

**Entities.** Each table keyed on `id`, `uuid` or `gid`, or on a column named after it
(`ticket_id`), is an entity keyed on that column, with the source's description of the table where
there is one. A table is not an entity when:

- it holds versions, snapshots, reports or statistics (Google Ads' `campaign_history`,
  `ad_group_stats`);
- it has a row per day or per period: a `day`, `date` or `date_day` column beside a bare `id`, or a
  start and end time;
- its source describes it as daily, or as one row per one thing per another;
- the source keys it on more than one column (NetSuite's `transactionline`, unique only within its
  transaction);
- its key repeats in the source's sample rows.

**Measures.** Each numeric column named as an amount, count, total, cost, duration or the like is a
measure, with the source's description. These are not measures:

- a column described as a flag or as deprecated;
- a setting, such as a limit, a timeout, or a `min_`, `max_` or `default_` value;
- any column of a history or snapshot table, which repeats each object's figures once per version.

**Relationships.** A `<name>_id` column that names another of the source's tables is a relationship
to that table's entity.

**Hand-written terms.** Five packs (`stripe`, `shopify`, `salesforce`, `hubspot`, `ga4`) also hold
hand-written terms, such as Stripe's charge amount in the currency's smallest unit.

- The Stripe and Shopify packs mark a customer's name, email address and phone number as personal
  data (see [Sensitive data and erasure](sensitivity.md)).
- The GA4 pack reads the BigQuery export's newest `events_YYYYMMDD` table, and leaves out the
  intraday and fresh tables.

### How a schema matches a pack

A pack's match blocks name the tables a typical sync of its source lands, each with at least two
columns that are not generic (not `id`, `name`, `email`, `status`, `created_at` and the like), in
Fivetran's or a Singer tap's naming. Airbyte names most streams as the source's API does, as the taps
do, so a schema Airbyte lands often matches the same blocks.

A schema matches a pack when it holds one of the blocks and something shows it comes from that
source:

- its name contains the source's (`stripe`, `fivetran_stripe`, a Singer target's `tap_stripe`,
  `analytics_123456` for GA4); or
- a loader landed its tables: any of those in [Loaders](inputs.md#loaders) except Census and
  Hightouch.

Generic names need more evidence:

- A block of generic table names alone (`users`, `orders`, `tickets`) with fewer than three columns
  that are not generic needs the schema's name. So an application's own tables match nothing, even
  replicated by Fivetran.
- Shopify's `orders` and `customers`, with their `financial_status` and `verified_email`, match
  wherever Airbyte lands them.
- A schema named for a source (`tap_jira`, `hubspot_dataset`) also matches its pack when it holds two
  of the pack's entity tables with their keys, as any loader names them.

### How packs bind

- Every pack that matches a schema binds. One schema that a loader fills from several sources (an
  Airbyte destination holding Stripe, Zendesk and HubSpot streams) gets each source's pack.
- Packs whose blocks hold in the same tables contend for them, and the best binds. It is chosen, in
  order: the one the schema's name points to, by the most specific of the packs' patterns
  (`*salesforce_history*` before `*salesforce*`); then the one whose block requires more tables;
  then more columns; then the name that sorts first.
- A table that a pack names but its block does not require is left to the pack that requires it.
  One that several bound packs name goes to the pack that names it exactly, or to none.
- Entities and measures are left off tables that Fivetran's history mode lands, with a row for each
  version (those with `_fivetran_active` or `_fivetran_start`).
- Packs bind once, after every repository is merged, so repositories that share a warehouse share
  its pack terms.

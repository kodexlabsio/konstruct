# Compiling metric queries

`konstruct compile-metric` writes the SQL for a metric asked for in the business's terms: lifetime
value by customer, or order amount by a customer's first name and month. You name entities and
properties, and Konstruct finds the tables. It compiles the question through the
[ontology](ontology.md) and never runs anything.

The SQL it writes:

- joins only along relationships the project shows many-to-one, onto keys shown unique;
- never adds up a value repeated from a coarser grain;
- always applies the filters the metric's definition requires;
- comes with every fact it rests on, and how far to trust each one.

A question that cannot be compiled that way is refused, with the reason.

```text
$ konstruct compile-metric order amount --by customer.first_name --by month --where "status = 'completed'" --since 2018-02-01
Compiled Order amount by customer.first_name, month

  relation    orders  one row per order
  read        added up with SUM
  confidence  inferred
  dialect     duckdb
  the aggregation SUM(orders.amount) is only inferred: Order amount does not declare how its values combine across rows; adding up orders.amount is read from its SQL

Path (1)
  order -> customer  many-to-one  orders.customer_id = customers.customer_id  declared

Facts (6)
  metric        Order amount                                declared
  column        orders.amount                               declared
  grain         orders: one row per order                   declared
  key           customers.customer_id                       declared
  relationship  orders.customer_id = customers.customer_id  declared
  aggregation   SUM(orders.amount)                          inferred

SQL
  SELECT
    customers.first_name AS first_name,
    DATE_TRUNC('MONTH', orders.order_date) AS order_date_month,
    SUM(orders.amount) AS order_amount
  FROM jaffle_shop.main.orders AS orders
  LEFT JOIN jaffle_shop.main.customers AS customers
    ON customers.customer_id = orders.customer_id
  WHERE
    orders.status = 'completed' AND orders.order_date >= CAST('2018-02-01' AS DATE)
  GROUP BY
    customers.first_name,
    DATE_TRUNC('MONTH', orders.order_date)
  ORDER BY
    customers.first_name,
    DATE_TRUNC('MONTH', orders.order_date)
```

## Ask for a metric

| Part | Written as | Means |
|------|------------|-------|
| Metric | `order amount`, `lifetime value`, `orders.amount` | A metric as [`konstruct metric`](ontology.md#entities-metrics-and-relationships) finds it: a name, a synonym, or a column that holds it. A name that finds several defined metrics is refused until one is named |
| `--by` | `customer` | An entity, grouped by its key |
| | `customer.first_name`, `first_name` | A property of an entity: a column of a relation holding it. A bare name is a column of the metric's own relation, else the property of the one entity reached that has it. A name that several entities have is refused, naming them |
| | `month`, `order_date:month` | A time grain (`day`, `week`, `month`, `quarter` or `year`) of the metric's time property, or of the one named before the colon. Weeks start on Monday in every dialect, and a timestamp is truncated as a timestamp |
| `--where` | `"customer.first_name = 'Ann'"` | A condition on properties, as SQL, each property named as in `--by`: a comparison, `IN`, `BETWEEN`, `LIKE` or `IS`, or a `NOT`, `AND` or `OR` of them. A bare property, a subquery, an aggregate or a window is refused |
| `--since`, `--until` | `2024-01-01` | The dates covered, on the metric's time property, whatever `--by` groups by: from `--since`, up to and not including `--until`, each written as a value of the property's own type |
| `--time` | `order.order_date` | The metric's time property, for a bare grain and for the range. By default it is the one date or time column of the metric's relation. With none or several, a bare grain or a range is refused until one is named |
| `--dialect` | `snowflake` | The dialect to write, any that sqlglot reads; by default the project's |

`--by` and `--where` can be repeated.

| Output option | Prints |
|---------------|--------|
| `--format text` | The result as above (the default) |
| `--format sql` | Only the SQL, for a pipe. A refusal then goes to standard error |
| `--format json`, `--json` | The whole result as data |

The command exits 0 when the SQL is written, 1 when the query is refused, and 3 when the name finds
no metric.

## Refusals

When every path to a property could repeat the metric's rows, the query is refused, naming the link.
From a customer to its orders is one-to-many, so customer lifetime value by order status would count
each customer once per order. A refusal has no SQL:

```text
$ konstruct compile-metric lifetime value --by order.status
Refused Customer lifetime value by order.status

  by order.status  customer -> order is one-to-many: each customer has many order rows, so joining them would repeat the metric on each, and count it more than once
    link  orders.customer_id = customers.customer_id
```

A query is also refused when:

- the metric is held at another grain than its relation's rows (see [The metric's rows](#the-metrics-rows));
- its values do not add up and the query does not keep one row per row of its relation;
- a required filter can be placed neither in the query nor in the column's SQL, or is still a dbt
  template Konstruct could not render (`{{ Metric(...) }}`) (see [Required filters](#required-filters)).

## Facts and trust

`facts` lists what the SQL rests on, each with its confidence (`verified`, `declared` or
`inferred`, as in [Confidence](ontology.md#confidence)):

- the metric and its column;
- the grain of its relation;
- each relationship and key the joins use;
- each required filter.

The result's `confidence` is the weakest of them. `flags` says in words which facts are only
inferred, such as:

- a metric Konstruct proposes from the code;
- a relationship read from a join alone;
- a grain a definition states for a relation that holds no key of it.

A project with no `definitions.yml` still compiles its proposed metrics, flagged.

## Other interfaces

| Interface | Use |
|-----------|-----|
| MCP `compile_metric` | `metric`, `by`, `where`, `since`, `until`, `time` and `dialect`, returning what `--json` gives, for an agent to answer a metric question with SQL that follows the ontology |
| Python | `Project.compile_metric(metric, by=..., where=..., since=..., until=..., time=..., dialect=...)` returns a `Compiled` with `sql`, `path`, `filters`, `facts`, `confidence`, `flags` and `refused` |

## How the SQL is written

### The metric's rows

- A metric that a column holds is read from that column's relation. Such a metric is a business
  term's column, or an aggregate or a measure column Konstruct proposes.
- Of the metric's columns, the one on a relation that holds the metric's grain, with a key shown
  unique, comes first, and a mart comes before its staging model.
- When the query groups by a key of that relation shown unique and never null, each row is one group
  and the column is read as it is. An example is `--by customer` for a metric held per customer. The
  key is shown by a `unique` and a `not_null` test that fail on any row, a primary key something
  enforces, or `konstruct verify`.
- Otherwise its values are added up with `SUM`. That is right only for values that add up: a sum or
  a count does; an average, a distinct count, a price or a balance does not. Such a metric is refused
  unless the query keeps one row per row of its relation.
- A metric whose own formula aggregates the rows of one relation (a dbt semantic layer metric, an
  entity count) is that formula over those rows, grouped.

How a term's column combines:

- A term's column says where its value is held, and not how it combines across rows. So the sum is
  read from the column's SQL, and is an `aggregation` fact that is only inferred.
- An average or a ratio that the definition describes in words, held in a column of sums or counts,
  is still added up. The flag says to check the sum against the definition.

A metric held at another grain than its relation's rows is refused. A value per customer on every
order row would be counted once per order, whether the definition states the grain or the column
copies the value from a relation of another grain.

### The joins

From the metric's grain, the joins follow only the steps the project shows join each of its rows to
at most one row:

- a relationship from its referring side to the key it refers to (many-to-one);
- a one-to-one, either way;
- a step between two relations holding the same entity, on that entity's key;
- a relation whose single grouping column names its grain joins that entity's relation on its key.

Of those paths, the one with the fewest relationships comes first, then the most trusted. A
relationship whose cardinality is not known, and one verify found the data contradicting, are never
walked, nor is a key verify found repeated.

### Keys shown unique

Every key a join lands on is shown unique, and is listed among the facts. It is shown by one of:

- a dbt test with no `where` config that fails on any row. A test with `severity: warn`, or an
  `error_if`, `fail_calc` or `limit` that lets rows fail, shows nothing;
- a primary key something enforces;
- [`konstruct verify`](verify.md).

These primary keys show nothing:

- one on Snowflake, BigQuery, Redshift, Databricks, Spark, Hive, Trino or Athena;
- one on ClickHouse, whose primary key is a sort key;
- one on T-SQL (SQL Server, Synapse and Fabric, taken together);
- a dbt constraint outside an enforced contract;
- an Iceberg identifier field.

The SQL is as right as those statements are. A key that repeats in the data despite its test still
repeats rows, which `konstruct verify` finds.

### Rows with no match

Joins are `LEFT JOIN`, so a row whose reference finds nothing still counts, under an empty group.

A condition on a property of a joined relation that is not true of the NULL such a row has there
leaves the row out, as the condition is in the `WHERE` clause. `flags` says so for each. This
applies to:

- a `--where`, such as the payments of an order whose customer is missing, for
  `--where "customer.region <> 'North'"`;
- a filter the metric's definition requires on a joined relation;
- `--since` and `--until` on a joined `--time` property.

To keep those rows, also allow the missing value, as
`customer.region <> 'North' OR customer.region IS NULL`. A condition true of a missing value is not
flagged.

### Required filters

Every filter the metric's definition requires (`filters` in [`definitions.yml`](definitions.md))
goes into the SQL's `WHERE` clause, on the relations the query reads. A column of another relation
holding the same entity is joined on its key.

A filter that the SQL of the metric's column already applies to the rows it aggregates, such as a
model that sums only orders not returned, is listed as applied there, with the model. That holds
when the filter applies to every source row the column's value is computed from:

- on every input of the value: not on only one side of a COALESCE or a sum, on one branch of a union,
  or in a CTE beside it;
- on the alias the value is read through. The ON of a `LEFT JOIN` holds only on the joined side. A
  filter on one alias of a table or CTE says nothing of another alias of it, nor does a filter on a
  column copied from another reading of the table, in a CTE, a subquery or an upstream model (such
  as the status of the order before each order);
- before any window or aggregate the value comes from, whether that window or aggregate is in the
  same SQL or in an upstream model;
- in every statement that writes the relation;
- on every upstream column the value is derived from.

That is Konstruct's reading of the SQL, so the filter's fact is inferred and flagged. A filter it
cannot show held, such as one in a graph an earlier version of Konstruct built, is not taken as
applied.

A filter that can be placed neither way refuses the query, as does one that is still a dbt template
Konstruct could not render (`{{ Metric(...) }}`).

### Filters that hold but are not shown

Some filters that do hold on the data are not shown held, so the metric is refused, and `check-sql`
reports the filter missing from a query of the column:

- a filter on a grouping column above the aggregate it groups, such as `WHERE status <> 'returned'`
  on a CTE grouped by customer and status;
- a filter on a grouping column of a grouped upstream model, in a model that reads it;
- a filter on another alias of the same table joined on its key, such as
  `WHERE o2.status <> 'returned'` with `o2.order_id = o.order_id`, for a sum of `o.amount`;
- an inner join to a subquery that applies the filter;
- `EXISTS` with the filter inside it;
- a value whose unfiltered parts cancel out, such as `b.s + b2.s - b2.s`.

Apply the filter to the rows before they are aggregated, in the model or in the query.

In the same way, a value its relation's SQL copies across a `LEFT`, `RIGHT` or `FULL JOIN`, on
either side of it, is refused unless the relation it is copied from is shown to hold the grain of
the metric's relation, even where the join cannot repeat it.

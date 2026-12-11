# Checking semantic layers

Data platforms serve business definitions as objects of their own: Snowflake semantic views,
Databricks metric views and Apache Ossie models. They are written by hand, generated from query
history, translated from another tool or converted from a BI model, and then trusted by whoever reads
them. `konstruct conform` checks each metric, key and relationship in them against what the code
computes, and fails when one disagrees with an approved definition.

```text
$ konstruct conform semantic_views/
sales_sv (snowflake semantic layer, read from semantic_views/sales_sv.sql)
  metric net_revenue  differs from Net revenue (term, by columns+name) [error]
      view:  SUM(payments.amount)
      code:  SUM(raw_payments.amount / 100)
      missing filter: status = 'completed' (approved definition: Net revenue)
      witness: where status = ...
  key orders.order_key  key-misfiled: is the key of entity order, a key and not a fact
  relationship orders_customers  ...
  4 of 6 metrics conform; 1 differ, 1 unbound, 0 unparsed.
```

## Check layer files

Give `konstruct conform` files, or folders of `.sql`, `.yaml` and `.yml` files:

| Layer | What is read |
|-------|--------------|
| Snowflake semantic view | A `CREATE SEMANTIC VIEW` statement in a `.sql` file, with its tables, relationships, facts, dimensions, metrics and `AI_VERIFIED_QUERIES`; or the YAML that `SYSTEM$READ_YAML_FROM_SEMANTIC_VIEW` returns, in a `.yaml` file |
| Databricks metric view | The YAML (a file, or the `view_text` of `DESCRIBE TABLE EXTENDED ... AS JSON`), or the `CREATE VIEW ... WITH METRICS LANGUAGE YAML` statement |
| Apache Ossie model | An Ossie file, read as `konstruct build` reads it (see [Apache Ossie models](ossie.md)) |

Expressions are parsed, never executed.

## Check the layers in the warehouse

```bash
konstruct conform --warehouse --view sales_sv
```

| Option | Effect |
|--------|--------|
| `--warehouse` | Also read the layers the project's Snowflake and Databricks connections serve |
| `--view NAME` | Read only this view from the warehouse. Repeat it for several |
| `--json` | Print `conform.json` (see [Output](#output)) |

- On Snowflake it reads every semantic view, or those `--view` names, with `SHOW SEMANTIC VIEWS` and
  `SELECT SYSTEM$READ_YAML_FROM_SEMANTIC_VIEW(...)`.
- On Databricks it reads each metric view `--view` names with `DESCRIBE TABLE EXTENDED ... AS JSON`.
- These are the only statements it runs. Each reads metadata: no view is queried and no model SQL
  runs.
- The project must be trusted (`konstruct trust`).

## How a metric is checked

Each logical table is mapped to the relation it reads, and each expression to the columns it reads.
The metric is then composed through the graph from those columns, as `konstruct explain` composes a
column, and compared by what it computes, however it is written (see
[Finding conflicting definitions](conflicts.md)). It is compared with:

1. **the approved definitions that apply**: a term in `definitions.yml` defined on a column the
   metric reads, and its required filters;
2. **other implementations of the same concept**: a metric of that name or synonym in an Ossie model
   the project holds, or in another layer given to the same command. A disagreement between two
   layers is reported once, as a pair that names both, whichever was read first.

### How serious a finding is

How the match was made sets the severity:

- **Error.** The metric answers to the approved definition by its name or a synonym, or its formula
  is an approved one, and it differs: the formula differs or a required filter is not held.
- **Warning at most.** The metric was matched only through the columns it reads. It is a candidate.
- A metric with nothing to compare with is `unbound`, and one whose expression does not parse is
  `unparsed`. Neither is ever `conforms`.

## Verdicts

| Verdict | Meaning |
|---------|---------|
| `conforms` | The identity test compared the metric's formula with another's and found it the same, with the error bound it reports on the finding. Never reported when only filters were checked |
| `differs` | The formula differs, with a witness (values at which the two give different results), or a required filter is not held |
| `unbound` | Nothing to compare the metric's formula with (see [Why a metric is unbound](#why-a-metric-is-unbound)) |
| `unparsed` | The expression, or a fact or dimension it reads, is not SQL Konstruct can read |
| `column-missing` | A fact, dimension or metric reads a column its relation no longer has |
| `key-misfiled` | A key the code tests unique is declared a fact |
| `key-untested` | A declared primary or unique key has no unique test in the code |
| `cardinality-contradicted` | A relationship refers the other way round to the code's, or has a cardinality the code contradicts |
| `unknown-join` | A relationship joins columns that no join, test or relationship in the code relates |

### Why a metric is unbound

A metric is `unbound` when:

- it has no formula to compare. When its approved term's required filters hold, the finding says so;
- its table is not in the graph;
- it is built on other metrics;
- it is non-additive by a dimension its expression does not hold;
- it aggregates a column of a parent table at the grain of its own table (see
  [A metric belongs to its table](#a-metric-belongs-to-its-table)).

## Output

- `--json` prints `conform.json`, with `format_version` 1: the layers read, a summary of counts, and
  the findings.
- Each finding has its `kind`, `name`, `verdict`, `severity` and `detail`. A metric's finding also
  has the expression as the layer wrote it, the code's composed formula with the conditions on its
  rows, what it was compared with and how the match was made, the missing filters, and the witness.
- The exit status is 1 when a finding is an error, so the command works as a check in CI.
- Without `--warehouse`, it also writes `konstruct-out/conform.json`: the same document, with the
  files it read. Layers read with `--warehouse` are not recorded.

### Keep a layer in step with the code

Commit `konstruct-out/conform.json`. `konstruct gate` then reads those files again and fails a change
(`platform-definition-differs`) that:

- makes a metric that conformed, or whose required filters held, an error; or
- leaves the graph without a table or column the metric reads.

A change that only removes or alters the metric it was compared with is reported as the pair of the
two. Removing it reports nothing.

## Details

### Missing filters

- A missing filter is reported only against an approved definition's required filter, or against a
  sibling implementation of the same concept. The finding says which.
- A metric that reads a mart column already has the mart's filters, as `konstruct check-sql` decides them, by
  resolved column and reading.
- The view's own filter (a Databricks metric view's `filter`) counts too.
- A metric's own conditions hold a required filter when every aggregate of the metric carries them:
  `AGG(x) FILTER (WHERE c)`, or `AGG(CASE WHEN c THEN x END)` under `SUM`, `COUNT`, `AVG`, `MIN` or
  `MAX`, with no `ELSE` or `ELSE NULL`.
- A `CASE` with another `ELSE`, or with several `WHEN` branches, keeps every row, so it holds no
  filter.
- A condition on only some of the aggregates holds nothing.

### A metric belongs to its table

- A metric aggregates the rows of its own table. `COUNT(*)` counts the rows of the relation its table
  reads, so a count on `orders` and a count on `line_items` are different metrics even when both are
  called `row_count`.
- A metric of `line_items` that sums `orders.o_totalprice` counts each order once for every one of
  its line items. That differs from what `orders`'s own metric computes, so it is `unbound` and says
  so.
- `MIN`, `MAX` and `ANY_VALUE`, which a repeated row does not change, are compared as usual.
- Two logical tables over one relation (role-playing dimensions, such as an order's placed date and
  shipped date) each resolve to that relation, and each is checked on its own.

### Compared with a reference SQL check

Snowflake's guide
[Getting Started with Apache OSI](https://www.snowflake.com/en/developers/guides/getting-started-with-apache-osi/)
checks a semantic view by writing each business question twice, once against the view and once as
reference SQL over the raw tables, running both in the warehouse and requiring zero differing rows.

- `konstruct conform` uses the code Konstruct has already read as the reference, so it needs no
  hand-written SQL and no warehouse run.
- It also checks keys and relationships, and reads Databricks and Ossie as it reads Snowflake.
- The reference SQL method measures the data the two queries return on the day they run.
  `konstruct conform` compares what is computed, and says "the same" only with the identity test's
  error bound.
- The platforms' own checks compare a representation with the formula it holds, structurally. They
  find a changed or missing formula, and do not decide whether it is equivalent to the code.

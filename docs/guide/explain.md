# Explaining a column

Lineage says which columns a value comes from. `konstruct explain` says how the value is calculated.
It inlines each column's CTEs, subqueries and aliases, then composes its SQL through every model and
SQL task upstream, so the formula is stated in terms of the source columns.

```text
$ konstruct explain customer_ltv.lifetime_value
Formula of customer_ltv.lifetime_value

Business terms (1)
  Customer lifetime value  holds it  definitions  definitions.yml

  = customers.customer_lifetime_value

In terms of sources
  = SUM(raw_payments.amount / 100)

Sources (1)
  raw_payments.amount

Step by step (3)
  customer_ltv.lifetime_value = customers.customer_lifetime_value
      filtered by  customers.customer_lifetime_value > 0
  customers.customer_lifetime_value = SUM(stg_payments.amount)
      grouped by      stg_orders.customer_id (first reading, through the first reference to its CTE)
      grouped by      stg_orders.customer_id (first reading, through the second reference to its CTE)
      left joined on  stg_customers.customer_id = stg_orders.customer_id (first reading, through the first reference to its CTE)
      left joined on  stg_customers.customer_id = stg_orders.customer_id (first reading, through the second reference to its CTE)
      left joined on  stg_payments.order_id = stg_orders.order_id (first reading, through the first reference to its CTE)
  stg_payments.amount = raw_payments.amount / 100
```

That chain crosses an Airflow SQL file, a dbt mart and a dbt staging model.

## Read the output

| Section | Shows |
|---------|-------|
| Business terms | The terms defined on the column, each holding it or reading it |
| `=` | The column's own expression, with CTEs and aliases inlined |
| In terms of sources | The same formula composed down to source columns |
| Sources | The source columns the formula reads |
| Step by step | Each column on the way, with its expression and the joins, filters and grouping that shape its rows. After `konstruct verify`, each step says whether the data confirmed it |

For a column with no expression, `konstruct explain` says why, with the build's warning when the SQL
that builds it could not be followed.

### Joins, filters and grouping

- The composed formula describes the value. The joins, filters and grouping listed under each step
  decide which rows feed it, so they are listed beside the formula.
- Each condition is labelled with where it applies, as [Reviewing changes](reviewing-changes.md)
  describes.
- The text output words the label (`grouped by`, `left joined on`) and says which steps it comes
  before, such as `(before the window functions)`.

### Relations read more than once

A query that reads a relation more than once, as a self-join does, gives each reading a name of its
own, such as `"orders#1"` and `"orders#2"` (see [Reviewing changes](reviewing-changes.md)).

- The text output of every command names a reading in words after the column, as
  `orders.amount (second reading)` and `raw_orders.order_total (read through stg_orders)`.
- `--json`, the lockfile and graph.json keep the labels.
- A formula composed through a reading of a model names what it reads through that reading. A model
  that reads `base` twice, where `base` reads `orders`, composes to
  `MAX(("orders#(base#1)".amount * 2) - ("orders#(base#2)".amount * 2))`. The readings the model
  makes of `orders` itself keep their own names.
- The same holds for a model read once, where the query also reaches what it reads another way. A
  model that joins `m` to `orders` names the orders `m` reads `"orders#(m)"`.

## In plain English

`konstruct explain COLUMN --english` adds the same formula worded in plain English, for a reader who
does not read SQL:

```text
$ konstruct explain orders.credit_card_amount --english
...
In plain English
  orders.credit_card_amount is the sum of ([amount] divided by 100 if [payment method] is 'credit_card', else 0).

  In orders
    - rows are grouped by [order id (stg_payments)], one row for each distinct value
    - rows are joined where [order id (stg_orders)] and [order id (stg_payments)] both have values and are equal, keeping every row of the left side, with no values from the right side where it has no match

  grain  one row per order: orders.order_id is its key, by the unique test on orders.order_id

Names (4)
  [amount]                   raw_payments.amount
  [order id (stg_orders)]    stg_orders.order_id
  [order id (stg_payments)]  stg_payments.order_id
  [payment method]           raw_payments.payment_method
```

A fixed grammar words the sentence from the composed formula. No language model writes it, so it
says what the SQL says and nothing more.

### How expressions are worded

Each kind of expression has one wording:

| SQL | Wording |
|-----|---------|
| `a * b` | a times b |
| `SUM(x)` | the sum of x |
| `COUNT(DISTINCT x)` | the number of distinct values of x |
| `COALESCE(a, 0)` | a, or 0 when a has no value |
| `CASE` | r1 if c1, else r2 if c2, else r3 (the first branch that holds wins) |
| `x IS NULL` | x has no value |
| `x <> 'a'` | x has a value other than 'a' |
| `x NOT IN (1, 2)` | x has a value that is not one of (1, 2) |
| `a = b` | a and b both have values and are equal |

### Missing values

- `NULL` is *no value* throughout.
- A test holds only where it is true, as in `WHERE` and `CASE`. So a negated test says what it needs,
  and a row with no value does not meet it.
- A column that is itself a test reads *is whether ...*. Where a value it tests can have none, the
  sentence adds that the column can then have no value, in place of true or false.

### Division and ordering

- Division says how the dialect divides. In Postgres and T-SQL it is *rounded towards zero when both
  are whole numbers*.
- Where division by 0 gives no value (MySQL, BigQuery's `SAFE_DIVIDE`), it says *with no value where
  b is 0*.
- An ordered window or `ORDER BY` says where rows with no value go (*no value last*). Dialects decide
  this differently when the SQL does not say.

### Column names

- Columns are named in square brackets by their words: `customer_id` is *[customer id]*. No column
  name can then read as part of the grammar.
- A column is named with its relation where two columns would read alike.
- It is always named with its reading where a query reads a relation more than once:
  *[amount (the second reading of orders)]*.
- A column of a `UNION` reads by its branches: *[amount (a)] or, in the other branch, [amount (b)]*.
- *Names* maps each wording back to its column.

### Brackets

Brackets keep the SQL's grouping wherever it matters, so two formulas that compute different things
never read alike:

- An operand that is itself an operation is bracketed, unless it continues a chain of plus and
  minus, of times, or of followed by.
- A phrase such as *the sum of x* is bracketed as an operand of arithmetic: *(the sum of x) plus 1*.

### Windows, rows and grain

- A window function names the rows it reads, their order and its frame. This includes SQL's default
  frame for an ordered window: from the first row to this row and the rows tied with it.
- The joins, filters and grouping of every relation on the way are worded the same way, nearest
  first.
- The grain comes from a bound term's `grain`, or from the key of the entity the relation holds (a
  unique test, a primary key).
- A bound term's required filters are worded too, and an approved measure's name leads the sentence.

### Parts quoted as SQL

A part the grammar has no wording for is quoted as SQL between backticks and listed under *Quoted as
SQL*. In the JSON, `verbatim` lists it. Such parts include:

- a subquery;
- a function the grammar does not know;
- a `NOT` of anything but a comparison;
- a list that holds `NULL`.

## Other interfaces

| Interface | Gives |
|-----------|-------|
| `konstruct explain COLUMN --json` | The result as JSON; with `--english`, the plain-English result under `english` |
| `konstruct describe NAME` | A column's expression, or a model's conditions |
| MCP `explain` | The same result for an agent, answering "how is this number calculated?"; its `english` argument adds the plain-English result |
| Python | `Project.explain(column)` and `Project.english(column)` |

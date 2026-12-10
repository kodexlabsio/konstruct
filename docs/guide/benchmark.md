# Benchmarking a Metric Against the World

Most teams define churn, revenue or order value once and never learn how unusual their definition is. `konstruct benchmark` sets each metric of the project against how public dbt projects define the same metric, and says where yours stands: which variant it is, how many projects use that variant, exactly how it differs from the most common one, and the nearest public projects, with links.

```text
$ konstruct benchmark order value
Benchmark: 2 metrics matched against the atlas of 769 public projects and 3747 definitions.

order value  defined by 73 public projects in 33 variants
  yours        a sum of amount; only where status not in (return_pending, returned)
  where        unlike any variant (0%)
  only yours   keeps rows only where status not in (return_pending, returned); no public project does
  variant 1    a sum of amount (29% of projects)
  variant 2    a sum of discount amount+quantity+unit price; NULL: coalesce (20% of projects)
  variant 3    a sum of amount; only where status = success; NULL: coalesce (8% of projects)
  No variant is the definition of 40% of the projects: there is no common definition to compare yours with.

Nearest public projects (3)
  https://github.com/dagster-io/dagster/tree/6e9e178.../python_modules/.../test_dagster_metadata  Apache-2.0  0.70  a sum of amount
  ...
```

Where one variant is the definition of at least 40% of the projects, a `Differs from the most common definition` table lists each condition, denominator or other part of the definition that yours has and it lacks, or the reverse, with how many of the projects have the condition.

Without a name, `konstruct benchmark` lists every metric of the project that the atlas has a concept for, with the variant it is and how many differences it has; `--json` prints the result, with a `format_version`, for a script or an agent. The MCP tool `benchmark_metric` and `Project.benchmark` give the same.

## The Atlas

The atlas is a file shipped in the package (`konstruct/semantics/atlas/atlas.json.gz`). It was read from 769 public dbt projects under the MIT, Apache-2.0 or BSD-3-Clause licence, by building each with Konstruct's own bounded fetch of a public repository: nothing in them is run. It holds 3747 definitions of 380 metric concepts, aggregated measures and metrics only: a column that is not aggregated, such as a status or a price, is no definition of a metric. Each project's URL, commit and licence is in `licenses/atlas-sources.txt`, with the copyright lines its licence text names. The licence texts are in `licenses/atlas-sources-licences.txt` and `licenses/atlas-sources-apache-2.0.txt`, and the NOTICE files of the Apache-2.0 projects in `licenses/atlas-sources-notices.txt`, which the package carries.

A definition is kept as structure, never as SQL: its aggregation, what a ratio divides by, whether it counts distinct values, the conditions on the rows, how NULL is handled, its grain and joins, and the fingerprint of its formula under the [identity test](conflicts.md) with the source columns named by their words, so two projects that sum an amount alike have the same fingerprint whatever their tables are called. Conditions are kept in a normalised form, with column names and literal values (`status not in (cancelled, returned)`), not as the SQL that wrote them.

Projects that are copies of one template (a course's or a starter's, whole, inside a larger project or altered) are one family: they define the same concepts and most of them with the same formula, which projects that merely track the same KPIs do not. A family counts once for a metric, so a template copied many times does not outvote the projects that wrote their own. A project that holds only one or two of a larger template's metrics cannot be told from one that wrote its own, and counts as such. A metric Konstruct only proposes for every entity (a count of its keys) is not read.

## How a Metric Is Matched

A metric's name (and its synonyms) is read as search by meaning reads it: abbreviations expanded, plurals made singular and each word folded to its concept, so `Number of orders` and `order count` are one concept. A `total` or `sum` at the start of a name is left out (`total orders` is `orders`) but not at its end (`order total` is the value of an order), a rate stays a rate (`return rate` is not `refund`), a measure `per` something is its own (`revenue per customer` is neither `revenue` nor `customer`), and a margin is not a profit. A metric is matched to the concept with that name, else to a concept whose words it contains and that ends in the same word (`customer churn` is a kind of `churn`), else to one of the same words in another order. A rate is also matched to the concept it is the rate of, where that concept is mostly ratios. A concept is benchmarked only where at least three projects define it. A metric the atlas has no such concept for is listed apart. A metric with several definitions in its project (a column and the columns that copy it) is read at the column it is defined in, and each distinct definition is benchmarked.

## Variants

The definitions of a concept are grouped into variants: two are one variant when they have the same structure (the aggregation, the numerator and denominator, distinct counting, conditions and NULL handling). A variant's share is the share of the projects that define the concept that define it so; a project that defines the concept two ways is in both. Where no variant is the definition of at least 40% of the projects there is no common definition: Konstruct says so, and tells no differences.

## How Yours Differs

The differences from the most common variant use the words of [conflicts](conflicts.md):

| Kind | What it says |
|------|--------------|
| `filter` | A condition only yours keeps rows by, or only the most common definition does, with how many projects have it |
| `aggregation` | Another aggregate (a sum against an average) |
| `formula` | With a facet: the `denominator` (another one, or yours has none), the `numerator`, `distinct` (distinct values counted or every row) or `nulls` (how NULL is handled) |
| `grain` | Another grain than any definition of the most common variant has; nothing is told where the grain of either is not known |
| `join` | Other joins than any definition of the most common variant has |

## Using It

| Interface | Use |
|-----------|-----|
| `konstruct benchmark [METRIC]` | The text above. `--json` for structured output, `--atlas FILE` to read another atlas |
| MCP `benchmark_metric` | The same, for an agent asked whether a definition is usual |
| Python | `Project.benchmark(name=None)` returns a `Benchmark` whose `metrics` each have `yours`, `variants`, `differences` and `nearest` |

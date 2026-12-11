# Searching the graph

`konstruct search` finds tables, columns, tasks, tests, dashboards and business terms in the graph.
By default it matches the words of their names and descriptions. With `--meaning` it also finds
them by what they mean, so a column called `net_sales_amt` answers a search for "revenue".

```bash
konstruct search lifetime value
```

```text
Customer lifetime value            term   approved  definitions.yml
    Total value of every payment a customer has made, across all orders and payment methods, in Australian dollars.
customers.customer_lifetime_value  model            models/customers.sql
customer_ltv.lifetime_value        table
```

## Search by name

| Option | Effect |
|--------|--------|
| `-k`, `--kind KIND` | Only this kind: `source`, `table`, `column`, `model`, `seed`, `snapshot`, `file`, `dag`, `task`, `test` or `exposure`. Repeatable |
| `-n`, `--limit N` | At most N results (default 20) |
| `-m`, `--meaning` | Also match by meaning (below) |
| `--json` | The results as JSON |

```bash
konstruct search -k column -n 5 amount    # the five best matching columns
```

`graph.html` has its own search box, opened with `Ctrl K` (see
[Search the page](viewer.md#search-the-page)).

## Search by meaning

Word search finds a column when the question uses its name. Search by meaning also finds it when the
name says nothing:

```bash
konstruct search --meaning revenue -n 3
```

```text
orders.revenue           table DOUBLE
stg_orders.rev           table                     sql/staging.sql
fct_sales.net_sales_amt  table         by lineage  sql/marts.sql
```

Here `raw.orders.revenue` is renamed `rev` in staging, and the mart computes
`rev - refund_amt_gbp as net_sales_amt`. Word search finds the first two, and only search by meaning
finds the third. It does so because:

- its name expands: `amt` is amount, and sales are revenue;
- its formula reads columns named for revenue;
- the columns upstream of it, and the business terms that define it, say the same.

Every kind of node can be found: columns, models, tables, sources, tasks, tests, dashboards and
business terms. `--kind column` keeps only some kinds.

### What a match rests on

Each result has a `score`. In `--json` and `to_dict()` it also has `matched`, what the match by
meaning rests on most:

| `matched` | The match comes from |
|-----------|----------------------|
| `words` | The node's own name, synonyms or description, read with the abbreviations and synonyms of data work (see below) |
| `lineage` | What its neighbours are called: the columns upstream and downstream of it, its table, and above all the business terms bound to it |
| `formula` | Its formula, composed through the columns upstream: the functions, operators and constants it uses and the columns it reads. A column that only copies or renames another computes nothing, so it never matches by formula |
| `structure` | Its place in the lineage: built from the same sources by the same path (in `similar` only) |

The abbreviations and synonyms of data work include:

- `qty` is quantity;
- `gbp` and sterling are pounds;
- sales and turnover are revenue;
- a cancellation is churn;
- a surname is a last name;
- revenue is also an amount, more faintly, so in a project that names nothing revenue, a question
  about revenue finds its amounts and totals.

### What is never a match

- A node is found only through a word, concept or formula token it shares with the question, never
  through shared letters alone.
- Words the project never uses are left out of the question, so a search for something the project
  does not hold finds nothing.

## Exact names first

Search by meaning is fused with word search, so it keeps everything word search finds:

- a node named exactly what was asked for comes first;
- a node both searches rank highly comes before one that only one of them finds;
- a question that reads as a formula, such as `price * quantity` or `coalesce(discount, 0)`, is
  answered by its formula: the columns that compute it, in place of the columns it names.

## Acronyms

A business term is found by its acronym and by its initials, in word search and in search by
meaning:

- `SNQI` finds a term named `Signal-to-Noise Quality Indicator (SNQI)`. A trailing group in
  parentheses is already a word of the name.
- `ROI` finds `Return on Investment`. The initials of a term's words count as an acronym of it when
  there are at least three, with and without the short words (`a`, `an`, `and`, `for`, `in`, `of`,
  `on`, `per`, `the`, `to`).
- A node that the query names ranks above a term that only abbreviates to it.
- Only the names of terms are abbreviated, and a name of one word has no initials.

## Find similar columns

`semantic.similar(graph, 'fct_sales.line_total')` lists the nodes most like one node: named alike,
near it in the lineage, computed by the same formula, or built from the same sources by the same
path. Use it to find the other copies of a measure.

## Other interfaces

| Interface | Search by meaning |
|-----------|-------------------|
| Python | `project.search('revenue', mode='semantic')`, with `kinds=['column']` to keep some kinds |
| MCP | The `search` tool with `mode='semantic'` |

## The index

- The first search by meaning makes the index and saves it as `konstruct-out/vectors.bin` beside
  `graph.json`, so a build spends nothing on it.
- The file holds the index and every node's blocks, with a digest of the graph they were computed
  from. A later search on the same graph, in any process, reads them from the file.
- After a build changes the graph, the first search computes the blocks again, reinserts only the
  nodes whose meaning changed (a renamed column, and the columns around it), and saves the file
  again.
- A file from another version of Konstruct is replaced.
- When the output directory cannot be written to, the index is made in memory each time.
- Everything is computed locally from the graph: no model is downloaded, no service is called and
  nothing leaves the machine. The same graph gives the same results on every machine.

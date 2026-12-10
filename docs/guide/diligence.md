# Diligence Packs

A lender, an acquirer or a board asks a company for its KPIs, and the answer is usually a spreadsheet: numbers typed by hand, definitions in footnotes, and nothing the reader can check without access to the warehouse. `konstruct diligence` turns the company's own code and warehouse into a pack the counterparty checks without the data. Each KPI is mapped to the company's governed definition, or reported missing; computed for each period; proven over the rows behind it, as [`konstruct prove`](proofs.md) proves a metric; and set against a standard definition, with each case where the company's formula gives another answer named. The counterparty verifies every proof and signature, samples rows the company must open, computes the deviations again with its own copy of Konstruct, and gets a verdict per KPI under a single first line.

```bash
konstruct diligence pack --as-of 2026-09-30 --sign-key company.key       # the company
konstruct diligence verify pack/ --public-key 3b6a27bc...                  # the counterparty
konstruct diligence verify pack/ --sample 30                               # asks for rows
konstruct diligence open requests/                                         # the company answers
konstruct diligence verify pack/ --data requests/                          # checks the answers
```

It reads the graph and the warehouse, whatever built them: plain SQL files, Airflow, Dagster, Spark, Looker, Power BI or dbt.

## The KPIs

Without `--request`, a pack holds the seven KPIs below. Each has a standard definition and a set of cases, a single source row with the answer the standard gives for it, which the deviations are computed from.

| KPI | Standard definition | Cases |
|---|---|---|
| Annual recurring revenue | Twelve times the monthly recurring revenue of the subscriptions active at the end of the period. One-off charges (set-up and implementation fees), professional services and usage that is not contracted are left out. | a recurring charge, a one-off charge, a services charge |
| Net revenue retention | The recurring revenue now of the customers who had recurring revenue twelve months before, over their recurring revenue then. Expansion, contraction and cancellation all count; customers won since are left out. | an expansion, a downgrade, a cancellation, a new customer |
| Gross revenue retention | The recurring revenue of twelve months before that the same customers still bring, each customer counted at no more than it brought then, over that revenue. Contraction and cancellation reduce it; expansion does not raise it; customers won since are left out. | as for net revenue retention |
| Logo churn | The customers who had recurring revenue twelve months before and have none now, over the customers who had recurring revenue then. A downgrade is not a cancellation. | as for net revenue retention |
| Gross margin | Revenue less the cost of revenue (hosting, support and delivery), over revenue, for the period. | a charge with its cost |
| Revenue | Everything invoiced for the period, recurring or not. | a recurring charge, a one-off charge |
| Revenue concentration | The largest customer's revenue for the period over the period's revenue. | none: the customers behind it are checked with [`diligence match`](#customers-and-concentration) |

A request names the KPIs a counterparty asks for, in JSON or YAML. A name the catalogue knows (`ARR`, `net dollar retention`, `gross retention`) takes its standard definition; any other is mapped and proven the same way, and has no standard to be compared with:

```yaml
kpis:
  - ARR
  - net revenue retention
  - name: Burn multiple
    question: How much is burned for each unit of new ARR?
```

## Making a Pack

`konstruct diligence pack` maps each KPI to a column of the company's project and the column of its model that names the period:

- **With Claude** (the default), an agent reads the project with the tools of [`konstruct ask`](ask.md) (search, define, describe, explain and read a file), lists the candidates for each KPI, maps each one or reports it missing with a reason, and computes the pack. It writes a short summary for the first page, which passes the [answer guard](ask.md): the model writes a reference to a computed figure, the guard renders it, and a number typed by hand is refused and sent back. The model never states a figure itself. It needs the `ai` extra and an API key, and takes the model and limit options of `ask`.
- **With `--no-model`**, each KPI is mapped by its names: a governed metric in `definitions.yml` named for it, or one of its synonyms, first, then a column named for it. The pack is the same for the same project and data, which is what CI wants.

The period column is the model's `period`, `month`, `quarter`, `date`, `day`, `week` or `as_of`. `--periods monthly` (the default) computes the `--count` months up to `--as-of` (default 12); `--periods quarterly` the last month of each of `--count` quarters (default 4). A KPI that flows over a period (revenue, gross margin, concentration) is reported missing in a quarterly pack when its model is monthly, since its last month is not its quarter; a stock KPI (recurring revenue, retention, churn) is read at the quarter's last month.

Each figure is proven as `konstruct prove` proves a metric, on the warehouse, read only, with the period as its condition, and signed with `--sign-key` (an ed25519 key you supply; Konstruct generates and stores none). The pack is one directory:

| File | Holds |
|---|---|
| `pack.json` | The manifest, `format: konstruct-diligence-pack` with a `format_version`: each KPI with its mapping, its figures (value, proof, Merkle root, leaves, signer), its definition (the composed formula and its digest, the aggregates, the filters, the sources, joins and grain), its deviations and its gaps; the pack's id and signature |
| `proofs/` | One `.kproof` for each KPI and period |
| `pack.md` and `pack.html` | The pack to read: one offline page, and the same in Markdown. Every figure links to its proof, and every KPI to its definition, deviation and lineage |

The committed rows, the `.kdata` file of each proof, are kept in `--private DIR` (by default beside the pack, `<pack>-private`) and never in the pack. The company keeps them to answer the counterparty's sample.

The pack's id is the BLAKE2b-256 of its canonical JSON without the id and signature, and the signature is the ed25519 signature of the id, in a domain of its own, so a proof's signature cannot be presented as a pack's.

## Deviations

A deviation is where the company's definition gives another answer than the standard one. For each case of a KPI, the source row is made from the columns the company's proof reads (an amount, a charge type, the revenue now and twelve months before) and the proof's own filters, shares and result formula are evaluated on it, as an audit evaluates them on an opened row. The case then reads:

- **agrees**: the company's definition gives the standard answer;
- **differs**: it gives another, said in words, such as "yours counts it (giving 12000); the standard leaves it out" for a one-off charge in recurring revenue, or "yours gives 1; the standard gives 0.8" for a downgrade in gross retention;
- **not applicable**: the definition reads no column the case needs;
- **undecided**: the proof's formula cannot be evaluated on one row (a nested proof).

A category such as the charge type is matched by its values: `subscription` is a recurring charge, `one_off` and `setup` one-off, `services` and `consulting` professional services. A KPI with a deviation that is proved is **verified with deviation**: the number is what the company's definition gives, and the pack says how that definition departs from the standard one.

## Verifying a Pack

`konstruct diligence verify PACK` needs only the pack. It checks:

1. The pack's structure, that its contents hash to its id, and its signature, against `--public-key` when given. An unsigned pack fails unless `--allow-unsigned`; a pack signed by another key fails.
2. For each figure: that its proof is in the pack and is the one the pack lists, that the value the pack states is the one the proof proves, that the proof's formula is the definition the pack states, that it is signed by the pack's key, and the proof's audit (its structure and digest, its id, its signature, that its shares, filters and result formula are what its composed formula derives, and its sum tree).
3. The deviations, computed again from the proofs with the verifier's own catalogue of standard definitions, and compared with what the pack states.

It prints a first line for the board, then each KPI's verdict:

| Verdict | Means |
|---|---|
| verified | Every figure is proved, by a definition that agrees with the standard one |
| verified with deviation | Every figure is proved; the definition departs from the standard one, and the cases say how |
| failed | A figure, its proof or its deviations do not hold, with what failed |
| missing | The company has no definition of it, with the reason it gave |

The exit status is 0 only when every requested KPI is proved.

### Sampling rows

A proof commits to its rows before the counterparty chooses which to see. `--sample N` writes a request beside each proof for N random rows and N points of the total amount, drawn from `--seed` (random by default) and the commitment. The company answers with `konstruct diligence open DIR`, which writes a `.kopen` file for each request from its private rows; rows changed since the pack was made no longer hash to the committed root, and are refused. `verify --data DIR` checks each opened row against the commitment and recomputes its share and filters; a changed row, or a request left unanswered, fails the KPI. [What a sample proves](proofs.md#what-a-sample-proves) gives the bounds.

### What a proof cannot recompute

A share or filter a proof cannot recompute from one row, such as a ratio of aggregates computed over a grouped subquery, fails the KPI unless the counterparty accepts its category with `--accept` (`nested`, `having`, `window` and the others `konstruct audit` names). The verdict then names what was accepted. Only a person accepts it: the MCP tool has no way to.

## Customers and Concentration

A concentration figure is a ratio; the customers behind it are checked against the counterparty's own records, such as a lender's list of the borrower's customers, by the [private data handshake](handshake.md), with no customer list leaving either side:

```bash
konstruct diligence match offer --table top_customers --column email -o offer.kh      # the company
konstruct diligence match answer offer.kh --table book --column email \
    --sum-column revenue -o answer.kh                                               # the counterparty
konstruct diligence match finish answer.kh -o receipt.kh                            # the company
konstruct diligence match finish receipt.kh --pack pack/                            # the counterparty
```

The counterparty learns how many of the company's offered customers it also holds, and its own total of their revenue, which `--pack` sets beside the pack's latest proven revenue. The files, protocol and threat model are the handshake's.

## From an Agent or Python

The MCP server serves `diligence_pack` (with no model, unsigned) and `diligence_verify`, and `konstruct.Project` has `diligence_pack`, `diligence_open` and `diligence_verify` (see the [Python API](../reference/python-api.md)).

## What a Pack Does Not Show

A pack proves that each figure is what the company's stated definition gives over the rows it committed to, and how that definition departs from the standard one. It does not show that the committed rows are all the rows that should have counted: a source the company leaves out of its warehouse is not in the proof. A sample bounds how many committed rows can be wrong, not how many are missing. A deviation is computed only for the cases of the catalogue, from the columns the proof reads; a departure the cases do not cover, or one in a column the proof does not read, is not found. See [Limitations](../reference/limitations.md).

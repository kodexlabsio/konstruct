# Answer receipts

An answer about the data rests on columns, their formulas and the business terms that say what they
mean. `konstruct receipts issue` records that basis when the answer is given. `konstruct receipts check`
says later, after any number of changes and builds, whether the basis still holds.

Use a receipt to cite an answer, and to find out when a change to the code or a definition makes the
answer out of date. A receipt checks the basis of an answer over time; to prove a number over the rows
behind it, use [`konstruct prove`](proofs.md).

```bash
konstruct receipts issue customer_ltv.lifetime_value --question "What is customer 3's lifetime value?" --answer "120"
konstruct receipts check
```

`receipts issue` prints a citation to put under the answer. On the example project:

```text
Relied on customer_ltv.lifetime_value = SUM(raw_payments.amount / 100); term 'Customer lifetime value' (approved 2026-10-30, owner Priya Shah). Lineage not checked against the data. Receipt r-7f3a9c1d2e4b.
```

## Issue a receipt

`konstruct receipts issue` takes what the answer rests on:

- columns;
- relations, meaning each of their columns;
- exposures, meaning the columns they read;
- business terms, meaning the columns they define, and the term itself.

`--question TEXT` and `--answer TEXT` record the question and the answer as given.

### What a receipt records for each column

- **The formula**, composed down to source columns as `konstruct explain` composes it, in a canonical
  form. Reformatting, renamed CTEs and passthrough models do not count as changes.
- **The rows**: the joins, filters and grouping of every relation on the way, composed the same way.
- **The sources** the formula reaches, and the column's type.
- **The business terms** bound to the column, from `definitions.yml`, vocabularies and ontology packs,
  with their status, owner, approval date and a version of their meaning.
- **Verification**: whether [`konstruct verify`](verify.md) confirmed the column's lineage, partly
  confirmed it, ran without exercising it, or was never run.

It records each business term the answer names, and each term bound to the relation of a column it
rests on, in the same way. The version of a measure defined by a formula, such as an Ossie metric,
includes the formula.

### What a receipt records about the build

- the build it answered from: the SHA-256 of `graph.json`, when it was built, and by which release;
- the commit checked out, and whether tracked files had uncommitted changes;
- the inputs changed since the build;
- the question and the answer, when they are given.

### What a receipt claims

A receipt says only what Konstruct recorded:

- A formula is derived from the SQL, without running it.
- The lineage is called confirmed only where `konstruct verify` confirmed it.
- A formula with a gap (a Python model, SQL that could not be read) is marked incomplete.
- A graph older than its inputs is named in the receipt.

## Check receipts

`konstruct receipts check` compares every receipt, or the ones it names by id or the start of one, with
the current graph, and gives each a status.

| Status | Meaning |
|--------|---------|
| `holds` | Everything it rests on is as it was. A rebuild, a reformatting or a change elsewhere in the project leaves a receipt holding |
| `stale` | Something it rests on changed (see below). Each change is shown with the formula before and after and, from git history, the commit that made it |
| `unchecked` | The graph is older than its inputs (with `--no-refresh`), so the check cannot say whether the receipt holds |
| `tampered` | The record does not match its digest: it was changed after it was issued |
| `unreadable` | The line is not a receipt (not UTF-8, not JSON, or missing what a receipt holds), a newer Konstruct wrote it, or it is in a file that is not a regular file |

A receipt is `stale` when:

- a column it rests on was removed;
- a column's formula, row conditions, sources or type changed;
- an approved term it rests on changed its meaning or status, is no longer bound to the column, or is
  no longer defined.

Other changes are reported as notes and leave the receipt holding: a lineage no longer confirmed by
`konstruct verify`, or a draft term reworded.

That a receipt holds says its basis is unchanged. It does not say the answer was right.

| Option | Effect |
|--------|--------|
| `ID ...` | Check only these receipts (default: every one) |
| `--no-refresh` | Do not bring the graph up to date first. A receipt the check cannot find changed in the older graph is then `unchecked` |
| `--no-history` | Do not read git history to say who changed what |
| `--json` | Print the result as JSON |

### Details

- When inputs changed since the last build, the check brings the graph up to date first, as
  `konstruct build -u` does.
- A receipt issued by a Konstruct that prints formulas in another canonical form (after an upgrade of
  the SQL parser) cannot be compared on its formulas and conditions. Those differences are set aside
  with a note, and the rest are compared.
- The check exits with status 1 when any receipt does not hold, so it can run in CI.
- `konstruct receipts show ID` prints one receipt as it was issued, and needs no graph.

## Where receipts are kept

Receipts are JSON lines in `konstruct-out/receipts/`, one file for each day (UTC) of issue, so old
receipts can be removed a day at a time. Nothing is sent anywhere.

- Only a newline ends a line.
- Each line carries `format_version` and a `digest`. The digest is `sha256:` and the SHA-256 of the
  UTF-8 bytes of the record without `digest`, written as JSON with its keys sorted, `,` and `:` as
  separators with no spaces, and every character written as itself, unescaped.
- A reader ignores fields it does not know, which a later release may add.
- Receipts are written and read only as regular files in a real folder. A symbolic link in place of the
  folder or of a day's file is removed before a receipt is written, and is not followed when receipts
  are read.
- The digest finds a record edited by hand or damaged. It is not a signature: whoever can write the
  file can write a new record with a matching digest, and a removed line is not found.

## From an agent or Python

- The MCP server's `receipt` tool issues a receipt as `konstruct receipts issue --json` does. The
  server's instructions ask the agent to call it after answering a question about the data, and to put
  the citation under its answer.
- {meth}`konstruct.Project.receipt`, {meth}`konstruct.Project.receipts` and
  {meth}`konstruct.Project.check_receipts` do the same from Python.

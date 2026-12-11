# Audit financial statements

`konstruct assure` audits a company's financial statement lines from its own code and warehouse. It
writes the audit as one signed directory, which a regulator, an investor or a board checks for
themselves without the company's data. Use it when someone outside the company needs to check the
statements, and the evidence must be something they can recompute.

Every conclusion in the audit is computed:

- each statement line is proved over the rows behind it, as [`konstruct prove`](proofs.md) proves a
  metric;
- revenue is sampled by monetary unit on the proof's Merkle sum tree, and each sampled line is vouched
  to the committed customer master;
- the journal is tested for late, weekend, rare-user, round, just-under-threshold, unsupported and
  duplicate entries;
- cash receipts and receivables are reconciled to what a bank and the customers confirm through the
  [private data handshake](handshake.md);
- the opinion follows from those figures by a stated rule.

An audit by `konstruct assure` is **not a statutory audit opinion by a licensed firm**, and it does
not replace one.

It reads the graph and the warehouse, whatever built them: plain SQL files, Airflow, Dagster, Spark,
Looker, Power BI or dbt.

## Try it

```bash
konstruct assure run --period FY2026 --materiality 100000 --sign-key audit.key     # the auditor
konstruct assure verify konstruct-out/assure/audit --public-key 3b6a27bc...       # anyone
```

The first line of the audit is the opinion. It names the statement lines it covers:

```text
Opinion: qualified, on the statement lines Revenue, Trade receivables, Deferred revenue, Cash
receipts and Cost of sales. The statements may be misstated by up to 245,215.75 at 95% confidence,
above materiality of 100,000.00: an upper misstatement limit of 160,885.19 from the sample of
revenue; known misstatements of 84,330.56 the journal tests found; ...
```

## Run an audit

`konstruct assure run --period PERIOD --materiality AMOUNT` maps each statement line to the company's
governed definition, proves it for the period on the warehouse (read only), runs the procedures and
writes the audit directory.

There are two ways to plan the audit:

- **With a crew of Claude agents**, the default. The agents map the lines, choose the procedures and
  write the findings. Every number in their text is a computed figure (see [The crew](#the-crew)).
  This needs the `ai` extra and an API key; without them the command exits with status 2.
- **With `--no-model`**, each line is mapped by its names and every procedure runs. The audit is the
  same for the same project and data, which suits CI.

| Option | Effect |
|---|---|
| `--period PERIOD` | The fiscal period, as the models' period column names it |
| `--materiality AMOUNT` | The amount above which a misstatement matters |
| `--period-end DATE` | The period's last day (default: 31 December of the period's year) |
| `--confidence C` | The confidence of the sample, from 0.5 to below 1 (default 0.95) |
| `--expected AMOUNT` | The misstatement expected, which enlarges the sample (default 0) |
| `--request FILE` | JSON or YAML listing the statement `lines` and the `journal` tests' settings (default: the five standard lines) |
| `--journal FILE` | The journal tests' settings, JSON or YAML, over the defaults |
| `--confirm LINE=RECEIPT` | A counterparty's handshake receipt for `cash_receipts` or `receivables` (repeatable) |
| `--confirm-state LINE=STATE` | The state file of your answer to that counterparty (repeatable) |
| `--counterparty-total LINE=AMOUNT` | The total the counterparty states it holds, such as every receipt of the period at the bank (repeatable) |
| `--seed HEX` | Your own bytes, mixed into the sample's seed with the commitment's root |
| `--sign-key FILE` | Sign the proofs and the audit with the ed25519 key in `FILE`. Konstruct generates and keeps no key |
| `-o/--output DIR` | The audit directory (default `konstruct-out/assure/audit`) |
| `--private DIR` | Where the committed rows are kept, never inside the audit (default `<audit>-private`) |
| `--warehouse WAREHOUSE` | A DuckDB file or `postgresql://` URL, read only (default: the one the build found) |
| `--no-model` | Map each line by its names and run every procedure, with no model |
| `--json` | Print JSON |

The crew also takes the model and limit options of [`konstruct ask`](ask.md): `--model`, `--effort`,
`--rounds`, `--max-requests`, `--max-tool-calls`, `--max-tokens`, `--timeout` and `--no-fallback`.

| Exit status | When |
|---|---|
| 0 | The audit is written |
| 1 | The model's conversation failed |
| 2 | An option, the request, a confirmation or the output directory is refused, or the SDK or credentials are missing |

Give a fresh `--seed` for each run, and keep it from the company until the run. A seed used before is
one the company may know. A seed typed on the command line shows in the shell's history and in process
listings.

### Choose the statement lines

Without `--request`, an audit holds five lines:

| Line | Key | Names it is found by |
|---|---|---|
| Revenue | `revenue` | revenue, sales, turnover, total revenue, net revenue |
| Trade receivables | `receivables` | receivables, trade receivables, accounts receivable, debtors, ar |
| Deferred revenue | `deferred_revenue` | deferred revenue, unearned revenue, contract liabilities, deferred income |
| Cash receipts | `cash_receipts` | cash receipts, receipts, cash received, cash collected |
| Cost of sales | `cost_of_sales` | cost of sales, cost of revenue, cost of goods sold, cogs |

A request names other lines, and may carry the journal tests' settings:

```yaml
lines:
  - revenue
  - name: Accrued income
    names: [accrued income, accruals]
journal:
  rare_user: {max_entries: 5}
```

A line nothing computes is reported missing, and the opinion says the audit is incomplete.

## Confirm cash receipts and receivables

Cash receipts are reconciled to the bank's receipts, and receivables to the customers' balances,
through the private data handshake. Each side holds its items as `KEY:AMOUNT` text: a bank reference
or customer, and its amount with two decimal places. An item matches only where both sides agree on
its amount. The auditor learns how many items matched and their total, and never the counterparty's
other items.

```bash
# The bank: its receipts as a column `key` of BNK00001:4827.20 lines, asking for a sum
konstruct diligence match offer --file bank.csv --column key --sum amount --state bank.state -o offer.kh
# The auditor answers with the ledger's receipts
konstruct assure confirm offer.kh --table raw.cash_receipts --key bank_ref --amount amount \
    --state cash.state -o answer.kh
# The bank finishes and sends its receipt
konstruct diligence match finish answer.kh --state bank.state -o receipt.kh
# The auditor's run reads the receipt
konstruct assure run --period FY2026 --materiality 100000 --sign-key audit.key \
    --confirm cash_receipts=receipt.kh --confirm-state cash_receipts=cash.state \
    --counterparty-total cash_receipts=5415275.26
```

`konstruct assure confirm OFFER` answers the offer with the ledger's items and amounts. The offer must
ask for a sum.

| Option | Effect |
|---|---|
| `--table RELATION` | The ledger relation (required) |
| `--key COLUMN` | The column that names an item (required) |
| `--amount COLUMN` | The column of an item's amount (required) |
| `--state FILE` | Where the secret is kept until the run (default `konstruct-handshake.state`) |
| `-o/--output FILE` | The answer file (default `answer.kh`) |
| `--min-overlap N` | The smallest overlap shown (default 10) |
| `--warehouse WAREHOUSE` | A DuckDB file or `postgresql://` URL |
| `--json` | Print JSON |

It exits with status 2 when the ledger cannot be read or the offer is refused.

- The run erases each state file, and the handshake's secret with it, once the audit is written. Each
  confirmation serves one run.
- A run that fails before then keeps the states, and can be run again into the same directory.
- The receipt is copied into the audit, and its digest recorded.

## Verify an audit

`konstruct assure verify DIR` reads only the audit directory and repeats every check. Each check holds,
fails with the reason, or is skipped.

```bash
konstruct assure verify audit/ --public-key 3b6a27bc... --seed 9f2c...
```

| Option | Effect |
|---|---|
| `--public-key KEY` | Fail unless the audit is signed by this ed25519 public key (64 hexadecimal digits, or a PEM file) |
| `--seed HEX` | The seed you gave the run: fail unless the sample was drawn with it |
| `--allow-unsigned` | Check an unsigned audit instead of failing it |
| `--allow-unpinned` | Exit 0 when every check holds though no `--public-key` pins the signer |
| `--accept CATEGORIES` | Accept these categories of what a proof cannot recompute, comma separated, as [`konstruct audit`](proofs.md#audit-a-proof) does |
| `--json` | Print JSON, with `complete` |

| Exit status | When |
|---|---|
| 0 | Every check holds and the audit is signed by the `--public-key` given, or every check holds and `--allow-unpinned` is given |
| 1 | A check fails |
| 2 | The directory holds no audit, `--seed` is not hexadecimal, or the files the audit names hold more than 256 MiB together |
| 3 | Every check holds, but no `--public-key` pins who signed the audit |

### What verify establishes

The checks show that the audit is self-consistent: each conclusion follows from the committed rows by
the stated rules. For anyone who runs `assure verify`, that means:

- each statement line is the number its stated formula gives over a committed set of source rows, and
  each line has a proof of its own;
- the revenue sample was drawn from the commitment's root and the seed the audit states, and each
  sampled row is the committed row, backed or not by an invoice reference and a customer in the
  committed customer master;
- the projection of the sample's misstatements to an upper limit is the arithmetic of monetary unit
  sampling on those items;
- every journal line a test flagged is a committed row that meets the test's rule;
- each reconciliation's difference is the arithmetic of the ledger's total, the matched total the
  handshake gave and the counterparty's stated total;
- the opinion is what the stated rule gives for those figures.

Two things depend on what the reader brings:

| Reader holds | What it adds |
|---|---|
| The auditor's public key, given as `--public-key` | Who made the audit. A file the company assembled and signed with its own key fails the signature, and a result in which every check holds is complete (exit status 0). Take the key from the auditor, never from the file |
| Neither | The audit is self-consistent, and nothing more: anyone with a key of their own could make and sign such a file. The headline says that nothing pins who made the file, `complete` is false, and the exit status is 3 |
| The seed given to the run, as `--seed` | The company could not choose the draw. Without it, a company that holds the rows could draw again with a seed of its choice and open the new points |

The audit does not establish:

- that the committed rows are all the rows that should have counted;
- that an invoice reference stands for a real sale;
- that the column each line was mapped to is the right definition. The run states the mapping, and
  the reader judges it against the company's definitions;
- which lines were asked for. The request is what the audit states: compare it with the request you
  made;
- anything a procedure did not test, such as the cut-off of costs, valuation, disclosures or the
  controls around the systems.

The [limitations](../reference/limitations.md#assurance) list each gap.

### What each check repeats

| Check | What it repeats |
|---|---|
| structure, id, signature | The format, a confidence from 0.5 to below 1 and a materiality above 0, the id from the contents, and the signature against `--public-key` |
| proofs | Every line the request names is in the audit; each proved line names a proof no other line or evidence population names; each proof's audit; each figure against its proof |
| journal tests | The journal's proof is the evidence's, and its tests ran to the audit's period end; each test is one of the seven, with the kind and settings its configuration states and a count equal to its flagged lines; each flag is opened from the journal's commitment and meets its rule; the known lines are the misstatement flags on revenue, and the known misstatement is their total |
| sample | The sample is of revenue, drawn from the revenue line's proof and vouched to the customer master's proof in the evidence |
| sample size | The plan from the committed population, materiality, confidence and expected misstatement |
| sample draw | The request from the commitment's root and the seed |
| seed | With `--seed`, that the draw used the seed you hold; skipped without it |
| sample openings, sample evidence | Each point opened to the leaf that covers it under the root; the items cover each slot of the draw once; each item's book value; each supported item's customer opened from the customer master; an item counted as known only when the journal tests flag that same row at its book value |
| projection | The upper misstatement limit from the items |
| reconciliations | Each reconciles cash receipts or receivables, once, from a proved line and a stated ledger total, with a counterparty total that is a number when one is stated; each receipt's digest; each difference's arithmetic |
| opinion | The opinion and findings from the figures above |

What a changed audit fails:

- An audit edited after it was signed fails its id and signature, and nothing it names is read.
- An audit edited and signed again fails on what changed. A changed row fails its openings (`its path
  does not lead to the committed root`).
- A misstatement counted as known that no journal test flags fails the journal tests and the sample
  evidence.
- A sample or journal from another commitment fails the sample or the journal tests.
- A sample drawn again with another seed fails the seed check when you give `--seed`.

## Read the audit directory

| File | Holds |
|---|---|
| `assure.json` | `format: konstruct-assure` with a `format_version`: the lines and their figures, the evidence, the sampling (plan, request, items, evaluation and each line of arithmetic), the journal tests and their flags, the reconciliations, the findings (each with links to its proof, openings or receipt), the opinion, the crew's narrative, the id and the signature |
| `proofs/` | One `.kproof` for each line and evidence population |
| `samples/` | The sample's `.krequest` and `.kopen`, the openings of the customers it was vouched to, and the openings of every flagged journal line |
| `confirmations/` | Each counterparty's handshake receipt |
| `report.md` and `report.html` | The audit to read, its first line the opinion. Every finding links to its proof, sample and reconciliation |

- The committed rows of each proof are kept in `--private DIR`, never in the audit.
- The id is the BLAKE2b-256 of the canonical JSON without the id and signature.
- The signature is the ed25519 signature of the id, in a domain of its own, made with `--sign-key`.

## Use it from Python and MCP

```python
audit = project.assure_run(period='FY2026', materiality=100_000, sign_key='audit.key')
print(audit.opinion['line'])
checked = project.assure_verify(audit.directory, public_key=audit.public_key)
print(checked.headline, checked.complete)
```

- `project.assure_verify` takes `seed` as `--seed` does. Its result's `complete` is true only when
  every check holds and the audit is signed by `public_key`.
- The MCP tool `assure_run` runs the audit with no model, unsigned. Reconciliations need
  `konstruct assure run --confirm`; without them the opinion says the audit is incomplete.
- The MCP tool `assure_verify` checks an audit. Without `public_key` it checks an unsigned audit too,
  and its headline and `complete` say that nothing pins who made the file.

## How it works

### Statement lines and evidence

- Each line is mapped to the company's governed definition: a metric in `definitions.yml` named for it
  or for one of its synonyms, then a column named for it.
- Each line is proved for the period, with the model's period column as the condition.
- Two evidence populations are proved beside the lines. The **customer master** (a count of the
  customers) is what the sample is vouched to. The **journal** (every journal line of the period) is
  what the journal tests read.
- The customer master is found by the names `customer master`, `customers` or `customer count`. The
  journal is found by `journal`, `journal total`, `general ledger` or `journal entries`.

### Monetary unit sampling

Revenue is sampled on its proof's Merkle sum tree, in which each journal line weighs its amount, so a
line is drawn in proportion to its value.

- **Size.** `n = ceil(BV x CF / (TM - EM x EF))`.
  - `BV` is the population the proof commits to.
  - `TM` is `--materiality`, and `EM` is `--expected`.
  - `CF` is the Poisson confidence factor for no misstatement at `--confidence`: 2.9957 at 95%, 2.3026
    at 90% and 4.6052 at 99%.
  - `EF` is the expansion factor of the AICPA table: 1.6 at 95%, interpolated between its points.
  - The interval is `J = BV / n`. The audit prints each line of this arithmetic with its numbers.
- **Selection.** Systematic: a start drawn in `[0, J)` and a point every `J` after it, each opened to
  the leaf whose share of the total covers it. A line as large as the interval is always drawn.
- **Seed.** The BLAKE2b-256 of the commitment's root and the auditor's `--seed`.
  - Without `--seed`, anyone can compute the draw from the root, so the company could not choose rows
    after committing.
  - With it, the company could not know the draw before it committed.
- **Vouching.** A sampled revenue line is supported when it names an invoice (`reference`) and its
  customer opens from the committed customer master. Otherwise its audited value is 0, and the reason is
  recorded.
- **Evaluation.** The cell method of the AICPA guide.
  - Items as large as the interval are counted in full.
  - Each other misstatement is a tainting of its interval. The taintings, largest first, are projected
    and given an allowance at the confidence factors for 1, 2 and more misstatements.
  - The upper misstatement limit is the projected misstatement, plus the basic precision `CF x J`, plus
    the allowance.
  - A misstatement the journal tests already found (a known misstatement) is counted there, and left
    out of the sample's evaluation.

### Journal entry tests

Each test runs over every committed journal line. Each line it flags is opened from the journal's
commitment, so a checker sees the row and checks the rule against it.

| Test | Flags | Settings (defaults) | Kind |
|---|---|---|---|
| `after_period_end` | Lines posted after the period end | `grace_days` (0) | exception |
| `weekend` | Lines posted on a weekend | `days` ([6, 7], ISO weekdays) | exception |
| `rare_user` | Lines posted by a user with fewer than `max_entries` entries in the period | `max_entries` (3) | exception |
| `round_amount` | Amounts of at least `minimum` that are a multiple of `unit` | `unit` (1000), `minimum` (10000) | exception |
| `under_threshold` | Amounts within `margin` under an approval threshold | `thresholds` ([10000, 25000, 100000]), `margin` (0.05) | exception |
| `unsupported_revenue` | Revenue lines whose reference is no invoice with a cash receipt or a receivable | none | misstatement |
| `duplicate` | Lines with the same `keys` as a line of an earlier entry | `keys` (account, amount, date, reference) | misstatement |

`--journal FILE`, or a request's `journal`, changes the settings:

| Setting | Default |
|---|---|
| A test's settings, as in the table above | as above |
| A test's `kind` | as above |
| A test's `enabled` | `true` |
| `columns`: the journal's column names | `entry_id`, `line_no`, `account`, `amount`, `entry_date`, `posted_at`, `user_id`, `source`, `reference`, `customer_id` |
| `revenue_accounts` | `[revenue]` |
| `support`: the relations whose invoice ids support revenue, as `[relation, column]` | `raw.cash_receipts` and `raw.ar_ledger`, by `invoice_id` |

- A misstatement test's flagged revenue is a known misstatement, and enters the opinion.
- An exception is reported as a finding for the auditor to follow up.
- A test that is turned off, has another kind or another setting, or could not run makes the audit
  incomplete. The opinion names it, with the setting it ran with. `unsupported_revenue` cannot run when
  a `support` relation cannot be read, and the opinion gives the warehouse's reason.
- Columns, revenue accounts and support relations that are not the defaults are stated in the
  opinion's first line, as `The journal was read with revenue_accounts = ["sales"], not the standard
  ["revenue"]`. They decide what every test sees.
- The tests run to the audit's period end.
- A sampled line counts as a known misstatement only when it is the same committed row a misstatement
  test flagged, at the same amount.
- Each journal line must have its own entry and line number, since the tests and the sample tell lines
  apart by them. A run refuses a journal that repeats one.

### Reconciliations

- The unreconciled difference is `|ledger total - matched total| + |counterparty total - matched
  total|`.
- The first part is what the ledger holds that the counterparty does not confirm.
- The second part is what the counterparty holds that the ledger does not, such as a receipt never
  recorded.

### The opinion

The opinion adds the upper misstatement limit of the sample, the known misstatements of the journal
tests and the unreconciled differences, and sets the total against materiality.

- **Unmodified** when the total is at most materiality and the audit is complete.
- **Qualified** when the total is above materiality, with each part named.
- **Qualified** when the audit is incomplete:
  - a line is not proved;
  - no sample was drawn;
  - the journal tests did not run;
  - a journal test did not run, was turned off, or ran with another kind or setting;
  - cash receipts or receivables were not reconciled.
- A misstatement found by two procedures (a fictitious invoice found by the sample and unconfirmed in
  receivables) is counted by each, so the total errs towards qualifying.

### The crew

Without `--no-model`, a crew of Claude agents plans the audit and writes its findings, through the loop
of [`konstruct ask`](ask.md):

- the **lead** maps each line to the column of the company's definition (or reports it missing, with the
  reason), chooses the procedures with the reason, starts the audit and writes the overview;
- the **substantive tester** writes the findings of the sample and the reconciliations;
- the **controls tester** writes the findings of the journal tests;
- the **Auditor** of [`konstruct crew`](crew.md) passes or strikes each claim the others wrote.

No agent writes a number or decides a conclusion.

- Every number in their text is a reference to a computed figure, which the [answer guard](ask.md)
  renders. A number typed by hand is refused and sent back.
- The sample, the tests, the reconciliations and the opinion are computed as they are with
  `--no-model`.
- The claims the Auditor passed are in the signed audit.

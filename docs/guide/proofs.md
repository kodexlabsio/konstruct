# Prove a metric to an auditor

A number reported to a board, an investor or an auditor is usually taken on trust: nobody can check
"revenue was 4.2M" without the analyst and the warehouse. `konstruct prove` computes a metric and
writes a proof file to go with it. `konstruct audit` checks that file without the warehouse, and can
ask the holder of the data to reveal a random sample of the rows behind the number.

It reads the graph and the warehouse, whatever built them: plain SQL files, Airflow, Dagster, Spark,
Looker, Power BI or dbt.

```bash
konstruct prove revenue.total_revenue --sign-key audit.key --as-of 2026-09-30   # the holder
konstruct audit revenue.kproof --sample 30                                       # the auditor
konstruct prove --open revenue.krequest                                          # the holder
konstruct audit revenue.kproof --data answers/                                   # the auditor
```

| Step | Who | What happens |
|------|-----|--------------|
| 1 | Holder | Computes the metric, commits to the rows behind it and writes `revenue.kproof` |
| 2 | Auditor | Checks the proof, then asks for a random sample of the rows in `revenue.krequest` |
| 3 | Holder | Reveals the rows asked for, in `revenue.kopen` |
| 4 | Auditor | Checks each revealed row against the proof |

## The ideas behind a proof

- **Commitment.** A commitment is a short fingerprint, the *root*, that fixes a set of rows. Once the
  root is published, the holder cannot change a row without the root changing.
- **Merkle sum tree.** Each row is hashed, then the hashes are hashed in pairs, and so on up to the
  root. Each node also records the totals of the rows beneath it, so the root fixes both the rows
  and what they add up to.
- **Leaf.** A leaf is one row of the calculation, with its share of the result: its addend in a sum,
  for example.
- **Opening.** To open a leaf, the holder reveals it with the hashes that link it to the root. The
  auditor can then check that the leaf was part of the commitment.
- **Sample.** The auditor picks leaves at random, after the root is published, and asks the holder to
  open them. Checking a random sample bounds how many rows can be wrong.
- **Signature.** The holder can sign the proof with an ed25519 key, so the auditor knows who made it.

## What a proof shows

A proof shows four things, and no more:

- **The holder committed to a set of rows** before the auditor chose which to look at. Without the
  rows, the audit checks that the root's stated totals give the stated number under the stated
  formula. That the rows beneath add up to those totals holds only up to the bound of the sample the
  auditor draws.
- **The formula and filters come from the code.** The formula that gives each row's share, the filters
  that admit a row and the result formula are derived from the composed formula and the conditions the
  proof states, which come from the code. With `--code`, they are derived from the code as it is now.
- **A random sample checks out.** The rows the holder opens are checked against the commitment and
  recomputed. The sample bounds, with a stated probability, how many committed rows can be wrong and
  how much of the amount can be.
- **Any change breaks the proof.** Change one source row, the formula or the result, and the proof
  breaks, with a message that says what. This holds provided the auditor has the `id` or root published
  with the number: a holder who changes a row and proves again gets a valid proof of another number,
  with another id.

It does not show that the committed rows are all the rows of the warehouse that should have counted,
and it does not hide the rows it opens. [What a proof does not show](#what-a-proof-does-not-show) lists
what else it leaves to the auditor.

## Make a proof

`konstruct prove METRIC` computes the metric in the same read-only sandbox as
[`konstruct verify --why`](verify.md#the-rows-behind-a-value): the DuckDB file attached read-only, a
Postgres transaction that is rolled back, or a sample of a remote warehouse in memory. It writes two
files:

| File | Holds | Who has it |
|------|-------|------------|
| `NAME.kproof` | The proof: JSON, versioned, public | The holder gives it to the auditor |
| `NAME.kdata` | Every committed row with its salt, one JSON line each | The holder keeps it |

By default they are written to `konstruct-out/proofs/`. `-o FILE` names the proof, and the data file is
written beside it.

| Option | Effect |
|--------|--------|
| `--where COLUMN=VALUE` | The row of the metric's model to prove, when the model has more than one row. Repeat it for a key of several columns |
| `--as-of TEXT` | The reporting date or period you state. It is recorded and signed, not enforced: Konstruct cannot tell which column of a source carries time |
| `--sign-key FILE` | Sign with the ed25519 key in `FILE` |
| `--warehouse WAREHOUSE` | A DuckDB file or `postgresql://` URL to compute in, read only (default: the one the build found) |
| `--rows N` | The most rows copied from any source (default 1,000,000) |
| `-o/--output FILE` | The proof file (default `konstruct-out/proofs/<metric>.kproof`); with `--open`, the openings |
| `--open REQUEST` | Answer an auditor's `.krequest` file (see [Ask for a sample](#ask-for-a-sample)) |
| `--data FILE` | With `--open`, the `.kdata` file the proof was made with (default: beside the request) |

### Which metrics can be proved

A proof is of an aggregate that splits into a share per row:

- `SUM`, `COUNT`, `MIN`, `MAX` and `AVG`;
- any formula over them, such as a ratio `SUM(amount) / COUNT(*)` or `COALESCE(SUM(x), 0)`.

These are refused, with the reason:

- `COUNT(DISTINCT ...)`, `SUM(DISTINCT ...)`, `MEDIAN` and window functions, which do not split into a
  share per row. `audit` also refuses a proof whose composed formula holds one, with or without
  `--code`, since no result formula can be derived for it.
- A metric computed row by row, which is not an aggregate.

A metric of a grouped model needs `--where COLUMN=VALUE` to pick its row, as `verify --why` does. A
model of one row needs none.

`prove` refuses to make a proof when a row does not bear out what the proof would state of it: a share
the formula does not give for the row's values, or a filter the row does not satisfy. It never leaves
the share or the filter out to make the proof pass. It also refuses when the rows do not add up to the
number.

### What the proof file holds

- **The result**, as text and as a value.
- **The formula**: its expression; the canonical formula composed down to source columns (the one
  `konstruct lock` pins); its digest; and whether it computes in floating point. The digest is
  `blake2b-256:` and the BLAKE2b-256 of the bytes `konstruct-formula`, a zero byte, and the formula's
  UTF-8 text.
- **The aggregates** the formula is made of (`SUM`, `COUNT`, `MIN`, `MAX` or `AVG`, each with the SQL of
  its share of an input row), the formula that turns them into the result (`$0 / $1`), and the filters
  a row must satisfy.
- **The lineage**: the source columns, the filters, the joins and the grain, and the column's lockfile
  pin (its fingerprint), which `audit --code` compares with the code.
- **The commitment**: the Merkle sum tree's root, the number of leaves, the total amount the tree
  weighs and the root's aggregates.
- **The code's commit**, whether tracked files had uncommitted changes, and the Konstruct release.
- **`as_of`**, the reporting date or period stated with `--as-of`.
- **Notes**, which `prove` wrote and the audit prints: what could not be recomputed, and which values
  are masked.
- **The signature**, when the holder supplies a key.

## Audit a proof

`konstruct audit PROOF` needs only the proof file. It runs six checks and reports each:

1. **structure**: the format and its version (this Konstruct reads version 1 and every later one it
   knows), every field the checks read, and that the formula's digest is the digest of its text.
2. **id**: the contents hash to the `id`. The message says if the proof was changed after it was made.
3. **signature**: valid for the key in the proof; with `--public-key KEY`, signed by that key.
4. **derivation**: the aggregate functions, the share of each, the filters, the result formula and
   whether the formula computes in floating point are what the proof's own composed formula and
   conditions give. A proof whose result formula says `$0 * 2` over a composed formula that says
   `SUM(amount)` fails here, even with its id and digest put right. With `--code`, the same derivation
   is made from the code as it is now, and the proof must equal it.
5. **aggregate**: the root's aggregates, put through the result formula, give the stated result, and no
   node states a sum larger than its mass. This is the check that the committed rows add up to the
   number. A relative difference of 1e-9 is allowed only where the composed formula computes in
   floating point (a division, `AVG`, a root, a cast to `DOUBLE` or `FLOAT`), which the audit derives
   itself.
6. **recompute**: every share and filter the proof states can be evaluated on an opened row (see
   [What the audit cannot check](#what-the-audit-cannot-check)).

`konstruct audit` exits with status 1 when a check fails, and each failure says what:

```text
aggregate: the committed rows aggregate to 15999.34 but the proof states 999999.99
```

Without `--code`, the audit says it did not compare the formula with the code: a `code` line reads
"skip", and `--json` gives `code_compared: false`. The proof's notes are printed under the checks.

| Option | Effect |
|--------|--------|
| `--public-key KEY` | Fail unless the proof is signed by this key: 64 hexadecimal digits, or a PEM `PUBLIC KEY` file |
| `--code` | Also compare the proof with the code as it is now (see [Check a proof against today's code](#check-a-proof-against-todays-code)) |
| `--sample N` | Write a request for a random sample of N leaves and N points (see [Ask for a sample](#ask-for-a-sample)) |
| `--seed HEX` | With `--sample`, the seed: 16 to 64 bytes (default: 32 random bytes) |
| `--method both\|leaves` | With `--sample`, what is drawn (default `both`) |
| `--data DIR` | Check the holder's openings in `DIR` |
| `--accept CATEGORIES` | Accept these categories of unchecked items, comma separated |
| `--accept-unchecked` | Accept every category of unchecked item |
| `--json` | Print the result as JSON |

A file of bare hexadecimal digits is refused as a public key, because it could as well hold a secret
key. Konstruct never prints the key it was given; it prints a short fingerprint of it.

### What the audit cannot check

What the audit cannot check does not pass silently. Each such item is listed under a category, and the
`recompute` check fails unless the auditor accepts exactly those categories.

| Category | What could not be checked |
|----------|---------------------------|
| `share`, `filter` | A share or filter that is not stated, or that the formula language cannot evaluate |
| `nested` | The shares of an aggregate nested in another. The leaves are then groups of rows, and are not verified against the rows beneath them |
| `having`, `window`, `limit`, `distinct`, `condition` | A condition no single row decides: `HAVING`, `QUALIFY`, `LIMIT`, `DISTINCT`, a filter over an aggregate |

`--accept having,window` accepts those categories, and `--accept '*'` or `--accept-unchecked` accepts
all of them. The audit then passes, prints "Accepted without checking" with each item, and reports
`accepted_unchecked` in `--json`, where `unchecked` lists every item and its category.

- **The result formula is never accepted unchecked.** It is always derived from the composed formula
  (for an aggregate of aggregates, from the outer expression). A proof whose result formula cannot be
  derived, or differs, fails `derivation`.
- An agent over MCP cannot accept unchecked items. The person who relies on the proof does, with
  `konstruct audit --accept`.

## Ask for a sample

A sum tree checked only at the root would let a holder commit to any rows that add up. So the auditor
asks for a random sample of the committed leaves, and the holder opens them.

1. The auditor reads the proof, then runs `konstruct audit PROOF --sample N`. This writes
   `NAME.krequest` with the proof's id and root, the number of leaves, the total amount, the sample
   sizes and a 32-byte seed from the operating system's random source.
2. The holder runs `konstruct prove --open NAME.krequest`, which needs the data file. It writes
   `NAME.kopen`: for each requested leaf, its content, its salt and its Merkle path (the hash, partial
   aggregates and mass of each sibling).
3. The auditor runs `konstruct audit PROOF --data DIR`, where `DIR` holds `NAME.kopen`.

**A request the holder does not answer is a failure.** The audit with `--data` fails when a requested
leaf or point is not opened, or when the file is missing.

**The seed must be fresh and unpredictable to the holder**, chosen after the commitment was published.
Then the holder committed to every leaf before knowing which would be asked for. A holder who can guess
the seed can make right only the leaves it expects to be opened.

### How the sample is drawn

The draws depend only on the seed and the root: they come from
`H(domain || seed length || seed || root || counter)` in counter mode. The holder cannot choose them,
and the auditor recomputes them. `--method` picks the draws:

- **By leaf**: the first N draws of a partial Fisher-Yates shuffle of the leaf indices. If N is at least
  the number of leaves, every leaf is asked for.
- **By amount**: N points, each independent and uniform in the total amount. The holder opens the leaf
  that covers each point by walking down the tree by mass, and the auditor checks that the opened leaf
  covers the point.

`both`, the default, draws both. `leaves` draws by leaf alone. `units` alone is refused, because points
of the amount do not find an error towards zero (see [What a sample proves](#what-a-sample-proves)).

### What is checked on each opened leaf

- **path**: the leaf, hashed, climbs through its siblings to the committed root, computing every node's
  aggregates and mass on the way. The path must have exactly the siblings a tree of that size gives
  that index.
- **recompute**: the share of each aggregate, and each filter and join condition the proof states, is
  evaluated as SQL over the leaf's own source rows. A share the formula does not give, or a filter that
  is not true for the row, fails with the leaf, the share or the filter, and the value the formula
  gives.

The formula language is the part of SQL business formulas are made of: arithmetic, comparisons, `AND`,
`OR`, `NOT`, `IS NULL`, `IN`, `BETWEEN`, `CASE`, `COALESCE`, `NULLIF`, `ABS`, and `CAST` to a decimal,
integer, double or text. It is evaluated exactly in decimal, with SQL's three-valued logic.

## What a sample proves

The two draws bound different things, and the audit prints the bound for each. Neither shows that
nothing is wrong: a single bad row among a million is found by a sample of 100 leaves with probability
0.01%.

### Bad leaves: the draw by leaf

A bad leaf is a row that does not give its share, a row that breaks a filter, a leaf that is not in the
commitment, or a node whose aggregates are not its children's (counted as every leaf below it). If k
of the n committed leaves are bad, a sample of N distinct leaves misses all of them with probability

```text
P(miss) = C(n - k, N) / C(n, N)  <=  (1 - k / n)^N
```

So it finds at least one with probability at least `1 - (1 - k/n)^N`.

- This counts leaves, not amount. 30 leaves find a fault in 5% of a million leaves with probability at
  least 78%, and 100 leaves with probability at least 99.4%.
- The smallest sample for a confidence c is `N >= ln(1 - c) / ln(1 - k/n)`.
- A bad leaf that states a small amount counts as much as one that states a large one. This draw finds
  it, and the draw by amount rarely does.

### Wrong amounts: the draw by amount

Suppose nodes that together state a fraction f of the total mass state more than is beneath them (an
inflated partial sum). Each of m points drawn in the total lands beneath such a node with probability
at least f, so all m miss with probability at most

```text
P(miss) <= (1 - f)^m
```

- f is a fraction of the **committed mass**, not of the result.
- The bound holds because a node's stated sum can differ from what is beneath it by at most twice the
  mass beneath it (it states at most the mass, and what is beneath it may be as low as minus the mass),
  and a node that states a sum of a fraction f of the total mass states a mass of at least f.
- It covers only errors that raise a node's magnitude. An error towards zero, such as a refund of
  -1,000,000 stated as a sum of 0 with a mass of 0, adds no mass and is found only by the draw by leaf.
- Rows that cancel (+1e9 and -1e9) give a large mass beside a small result, and the points land mostly
  on them. The audit prints the mass divided by the absolute result, and warns when it is over about
  10: the bound then says little about the result.

### What only the draw by leaf finds

- A node's stated `COUNT`, or the count of an `AVG`, may not exceed the leaves beneath it, which the
  audit checks at every node it reaches.
- A wrong `MIN` or `MAX`, an error within those limits, and a row left out of the amount by
  understating its share are not bounded by amount. Only the draw by leaf finds them.

## What a proof does not show

- **That no contributing row was left out.** The audit shows that the committed rows give the number.
  Whether the warehouse holds another row that should have counted is something only someone with the
  data can show. The proof binds the holder to a set of rows; it does not bind the world to that set.
- **That the rows are the warehouse's.** A holder who changes a source row and proves the result gets a
  valid proof of another number. Its root differs from the one published earlier, and that is what
  shows it. Publish the `id` or the root with the number.
- **That the formula is the right one, or that the text of the proof is the code's.** The composed
  formula and the conditions are the holder's text, and the audit holds the shares, filters and result
  formula to them. `audit --code` says whether they are the ones in the code now; it does not say they
  are the ones the business meant.
- **That the rows are hidden.** An opening reveals whole source rows, every column of each, and its
  siblings' partial aggregates and masses, which are sums over other rows. Open a sample only for an
  auditor who may see those columns.
- **That no leaf is duplicated.** The duplicate of a leaf is a leaf of its own, with its own salt. The
  audit does not look for two leaves that hold the same source row.
- **That the evaluator and the warehouse agree on every operation.** The audit evaluates in decimal
  with SQL's three-valued logic, which can differ from the warehouse: integer division in PostgreSQL,
  where `7 / 2` is 3; rounding half to even in one engine and half away from zero in another; the order
  of text, by byte here and by collation in the warehouse. A proof whose formula depends on any of them
  can fail an audit the warehouse would pass, or the reverse.
- **That the auditor's seed was unpredictable.** A seed the holder could guess, or a request the holder
  was free to leave unanswered, proves nothing.
- **Masked values.** The values of sensitive columns (see [Sensitive Data](sensitivity.md)) are masked
  in the committed rows, as in `verify --why`. A share from one cannot be recomputed, and the proof
  says so.

## Check a proof against today's code

`konstruct audit PROOF --code` also compares the proof with the project as it is now. The proof holds
the lockfile pin of the metric's column: its formula composed down to source columns, the row
conditions, the sources and the type, and a fingerprint of them. The audit compares that pin with the
current build, as `konstruct lock --check` compares a pin, and derives the shares, filters and result
formula from the current pin to compare them with the proof's.

When they differ, the audit exits with status 1 and says what changed: the formula before and after,
the conditions and sources added and removed, and, from git history, the commits that changed them.

```text
The code
  The code no longer says what the proof states:
    shop.main.revenue.total_revenue  (revenue.total_revenue)  conditions
    ...
    changed in 5f0e1d2: count cancelled orders too
```

A change that only reformats the SQL, renames a CTE or moves a passthrough model leaves the proof
holding, as it does for a pin.

## From an agent or Python

- `konstruct prove` and `konstruct audit` print text, or JSON with `--json`.
- The MCP server has `prove_metric`, which writes the proof and its data file under
  `konstruct-out/proofs/`, unsigned, and `audit_proof`, which only reads. The MCP tool takes a public
  key as hexadecimal digits only.
- The Python API is `Project.prove`, `Project.audit` and `Project.open_proof`.
- The proof file is JSON with `format_version`, and readers accept every earlier format.

Prove and audit times on a million rows are in [Performance](../performance.md#verifiable-metrics).

## How it works

This section gives the protocol exactly, for an auditor who wants to check a proof with other tools.

### The leaves

A leaf is one input row of the step that computes the metric, as `verify --why` finds it. Rows a filter
or a join removed are not leaves. A leaf holds:

- the source rows that make it up, every column of each, with its relation's full name;
- its **share** of each aggregate: the addend of a `SUM` or `AVG`, 1 or 0 for a `COUNT`, the candidate
  of a `MIN` or `MAX`;
- a **salt** of 32 random bytes. The salt stays in the data file and is revealed only when the leaf is
  opened, so that a node's hash does not let anyone confirm a guess at the row beneath it.

Values are encoded canonically:

| Value | Bytes |
|-------|-------|
| `NULL`, `false`, `true` | `00`, `01`, `02` |
| a number (an integer or a decimal) | `03`, the scale as a byte, the mantissa as 16 big-endian bytes, normalised so that `1.50` and `1.5` are one value |
| a float | `04` and the 8 little-endian bytes of the double (negative zero as zero, every NaN as one) |
| text | `05`, its byte length as a LEB128 integer, its UTF-8 bytes |
| a date, a time, a timestamp, bytes in hex | `06`, then the kind and the text printed as text |

- A source row is its relation's name, its number of columns, and each column's name and value, in
  byte order of the name.
- A row whose cells have two names that differ only in case is ambiguous, and the proof fails on it.
- A leaf is `L`, its salt (a length and the bytes), its number of rows, its rows in byte order of their
  encodings, its number of shares, and the shares.

### The tree

Each node holds the partial aggregates of the leaves under it:

- for a `SUM`, the exact decimal sum (or nothing while there is no value);
- for a `COUNT`, the count;
- for an `AVG`, the sum and the count;
- for `MIN` and `MAX`, the extreme.

Each node also holds its **mass**, the amount it weighs: the sum over its leaves of the absolute value
of each `SUM` and `AVG` share, in millionths and rounded up (1 for a leaf with no such share). All
hashes are BLAKE2b-256, computed by the assembly routine for the architecture.

```text
leaf hash = H(00 || encoding(leaf))
bytes(n)  = partials(n) || mass(n) as 16 big-endian bytes || hash(n)
node hash = H(01 || bytes(left) || bytes(right))
root      = H(02 || leaf count as 8 big-endian bytes || bytes(top node))
```

- A parent's hash covers **both children's** partial aggregates, masses and hashes, and never its own.
- The verifier climbing from an opened leaf computes the partials and mass of every node on the way from
  its children. What a sibling states is bound by the parent's hash, and what a node states of itself
  is checked against its children. A node that states more than its children give is found by any
  opening beneath it.
- A node's stated `SUM` or `AVG` sum must fit in the mass beneath it. A node cannot state a large sum
  without stating a large mass, which the draw by amount reaches.
- Leaves are in the order of their hashes, so the same rows and salts give the same root whatever order
  they were read in.
- The tree is RFC 6962's: leaves paired from the left, and an odd node at the end of a level carried up
  unchanged. A leaf's path has the number of siblings its index and the leaf count decide.

### The proof's identity and signature

- The proof's `id` is `H("konstruct-proof-id" || 00 || canonical(proof without id and signature))`,
  where `canonical` is JSON with keys in byte order and no spaces.
- The signature is ed25519 over `"konstruct-proof-v1" || 00 || id`, verified strictly.
- The key is the one the user supplies with `--sign-key FILE`: 64 hexadecimal digits, a PKCS#8 PEM
  from `openssl genpkey -algorithm ed25519`, or the 32 raw bytes. Konstruct never generates a key,
  never stores one, and reads the file only for the one command.
- Without a signature, the `id` shows that the contents were not damaged, and nothing more. Anyone can
  make a proof, so trust an unsigned proof only through an `id` published somewhere you trust.

### Limits

A hostile file gives an error, never a crash.

- A proof is at most 16 MiB, a request 1 MiB, a file of openings 512 MiB, a data file 8 GiB and a key
  file 16 KiB.
- A request asks for at most 100,000 leaves and 100,000 points, and its seed is 16 to 64 bytes.
- A proof is of at most 5,000,000 leaves.
- A decimal has an exponent of at most 80.
- The evaluator refuses a formula text of more than 64 KiB or 4,096 tokens.

A proof fails `derivation` before any of it is parsed when it has:

- more than 64 aggregates or 256 conditions;
- more than 2,000 opening brackets (of any kind) and `CASE`;
- more than 100,000 characters of formula and conditions;
- brackets and `CASE` nested more than 256 deep.

With `--code`, a pin or relation in the proof is refused the same way when it has more than 100,000
characters in a string or 1,000,000 in all, or such nesting or such a number of openers.

How those limits are measured:

- Nesting is measured on the tokens of the SQL in the dialect that parses it (the project's, for a
  pin). A bracket inside a comment or a string does not hide it, and a closer lowers the depth only for
  its own kind of opener.
- A formula or condition that dialect cannot tokenise is refused.
- Whatever is read is read on a thread with a large stack.

Other refusals:

- A proof that lacks a field the derivation reads (`formula.predicates`, `lineage.conditions`) fails
  `structure`.
- A column name that mixes scripts, or is not in Unicode normal form NFKC, so that it can be mistaken
  for another, fails `derivation`.

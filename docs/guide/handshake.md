# Private data handshake

Two organisations considering a data partnership, or two business units under different controls,
often want to know three things before they share anything: how many customers they have in common,
what those customers are worth to one of them, and whether their definitions of a customer, an active
user or revenue agree. `konstruct handshake` answers these with three files that travel over any
channel (an email attachment, a shared bucket, a pull request), with no third party, and without either
side's customer list leaving its machine.

```bash
konstruct handshake start --entity customer --key email --sum revenue -o offer.kh   # side A
konstruct handshake answer offer.kh -o answer.kh                                    # side B
konstruct handshake finish answer.kh -o receipt.kh                                  # side A
konstruct handshake finish receipt.kh                                               # side B
```

Each step prints what its file reveals:

- Side A learns how many customers both sides hold.
- Side B learns the same count, if A sends the receipt, and the total of its own `revenue` over those
  customers.

A party that follows the protocol and sends its real list learns no more than that: not who the shared
customers are, and nothing about a customer the other side does not hold. A party that picks what it
sends can learn more, as the [threat model](#threat-model) sets out.

## How it works

The protocol is *private set intersection*: a way for two parties to find how many items their lists
share without showing each other the lists. Each side scrambles its identifiers with a secret only it
holds. Scrambling twice, by both secrets, gives the same result in either order, so an identifier held
by both sides ends up the same on both lists, while neither side can unscramble the other's.

1. **Start.** Side A normalises each identifier (an email address, say), hashes it to a point of the
   ristretto255 group and multiplies the point by a secret scalar `a` that only A holds. The list is
   padded with random points, shuffled and written as the offer. Since a point is a hash multiplied by
   a secret, a guessed identifier cannot be checked against it: hashing every address in a dictionary
   gives nothing to look up.
2. **Answer.** Side B multiplies each point of the offer by its own secret `b` and shuffles them. It also
   sends its own identifiers multiplied by `b`, padded and shuffled. With a sum, each of B's identifiers
   carries its value encrypted under a key only B holds.
3. **Finish.** Side A multiplies B's points by `a`. An identifier held by both sides is now the point
   `ab` times its hash on both lists, so the number of points that appear twice is the size of the
   overlap. A learns nothing else from the lists, because they are shuffled and a point says nothing of
   its identifier. A adds the encrypted values of the shared identifiers, refreshes the total with new
   randomness and writes it into a receipt. The receipt tells B the count and carries the encrypted
   total, which only B's key opens.

The sum uses additive ElGamal encryption, in which encrypted values can be added without decrypting
them. So the sum is of the values the answerer holds, and only the answerer reads it. To learn what the
overlap is worth to side A as well, run a second handshake with the roles swapped. All of the work is
done by the native core.

## What each side learns

For a party that follows the protocol with its real list:

| | Side A (started) | Side B (answered) |
|---|---|---|
| Size of the other's list | B's list to the nearest `--pad` | A's list to the nearest `--pad` |
| Size of the overlap | Always in what its files hold; its tool shows it if at least `--min-overlap` | Only if A writes a receipt |
| Which customers are shared | No | No |
| Total of B's values over the overlap | No | Yes, with a receipt |
| Any single value of the other side | No | No |
| Whether the definitions agree | Yes | Yes |

A file holds no identifier, no hash of an identifier and no value in the clear. The order of a list says
nothing of the order of the rows it was read from. None of this holds against a party that chooses its
inputs: see the [threat model](#threat-model).

## Choose the data

Konstruct needs to know which column identifies a customer and which holds the value. It reads them from
the project's ontology and definitions, or from names it is given, so it works on any SQL project and
needs no dbt.

| Source | How to name it |
|---|---|
| The ontology | `--entity customer --key email` finds the entity `customer` in the [ontology](ontology.md) and its column named `email`. `--sum revenue` (or, when answering, the offer's metric) finds the metric in the same relation |
| Plain names | `--table customers --column email`, and `--sum-column revenue` when answering, with `--warehouse` naming a DuckDB file or a `postgresql://` URL (default: the project's own warehouse) |
| A file | `--file crm.csv --column email`, or a `.tsv` or `.parquet` file |

How the rows are read:

- The rows are read with a single read-only query.
- A row with a null identifier is dropped, and a null value counts as zero.
- Rows that share an identifier are merged, and their values added.
- The metric must be a column of the relation that holds the key. For a metric held elsewhere, point
  `--table` at a relation that holds both, or name the column.

### How identifiers are written

Two parties intersect only on identifiers they write alike. `--normalise` names the rule. The answerer
follows the offer's rule, and an answer with another rule is refused.

| Rule | What it does |
|---|---|
| `text` | Trims, collapses white space and lower-cases. The default |
| `exact` | Uses the value as it is |
| `email` | `text`, one `@`, and a domain with a dot. The default for a key named for an email address |
| `email+plus`, `email+dots`, `email+plus+dots` | Also drops a `+tag`, or the dots of the local part with `googlemail.com` read as `gmail.com`. These merge addresses that can belong to different people, so they are opt-in |
| `phone`, `phone:44` | E.164 digits. A number without `+` or `00` needs a country code (`phone:44`) |

A row that does not fit its rule (an email without an `@`) is left out and counted in the step's output.

## Options

| Option | Steps | Effect |
|--------|-------|--------|
| `--entity NAME` | start | What the identifiers identify, such as `customer` |
| `--key COLUMN` | start, answer | The entity column that identifies one instance (when answering, default: the offer's key) |
| `--sum METRIC` | start, answer | Ask the other side to total this metric over the overlap (when answering, default: the offer's) |
| `--no-sum` | answer | Answer without sending values |
| `--table`, `--column`, `--sum-column`, `--file`, `--warehouse` | start, answer | Name the data directly (see [Choose the data](#choose-the-data)) |
| `--normalise RULE` | start, answer | How identifiers are written (default: from the key's name). The answerer must follow the offer's rule |
| `--pad N` | start, answer | Round the list up to a multiple of N (default 1000 when starting, the offer's when answering) |
| `--min-overlap N` | start, answer | Withhold an overlap smaller than N (default 10) |
| `--scale N` | answer | Decimal places kept of each value (default 2) |
| `--valid-for TIME` | start | How long the offer can be answered: `7d`, `12h`, `30m` (default 7 days, at most 31) |
| `--state FILE` | every step | Where this side keeps its secret (default `konstruct-handshake.state`) |
| `--deadline SECONDS` | every step | The longest a step may take (default 3600) |
| `-o/--output FILE` | every step | The file to write (default `offer.kh` or `answer.kh`). When finishing with an answer, the receipt to write |
| `--json` | every step | Print the result as JSON |

## Sizes, padding and the minimum overlap

`--pad N` rounds each list up to a multiple of `N` with random points that match nothing. The exact size
of a list is hidden; only its bucket shows. A larger `N` hides more.

`--min-overlap N` controls what each side's tool shows and what the receipt tells the other side:

- Below the minimum, side A's tool says only that the overlap is too small, and a receipt carries no
  count and no total, so the other side learns nothing from it.
- Each side states its minimum, and the larger of the two applies.
- An offer smaller than the answerer's minimum is refused before any work, because it could never give
  a result that is shown.
- The minimum protects nothing from the side that holds the files. Side A's state and side B's answer
  always determine the size of the overlap, and a person who reads them, or edits the minimum in them,
  learns it.

## Sums and their bound

A sum needs additive encryption. Konstruct uses exponential ElGamal on ristretto255: a value `v` is
encrypted as a pair of points, and pairs add. Reading a total back is a discrete logarithm, which is
feasible only for a small number. So the total of the values is limited to **2^40 - 1**
(1,099,511,627,775) in the unit of the values, and is found by baby-step giant-step in about a second.

- Values are scaled to whole units first. `--scale N` keeps `N` decimal places, so the bound is about 11
  billion currency units at two places and 1.1 trillion at none. Use a lower `--scale` for larger
  totals.
- Values are rounded half to even, and must not be negative.
- A single value of more than the bound is refused when the rows are read.
- Before encrypting anything, the answerer refuses a total of all its values past the bound, so a sum
  that cannot be read back is never produced.

## Compare definitions

When both sides resolve the entity and the metric through their ontology, each file carries a SHA-256
digest of each definition it states, over its normalised wording:

- `entity.definition`
- `metric.definition`, `metric.unit`, `metric.currency`, `metric.aggregation`, `metric.grain`,
  `metric.filters` and `metric.formula`

The answer and the result list each as `agree`, `differ`, `only you state it` or `only they state it`.
Only equality can be read from a digest, but a short wording (a currency code) can be guessed from it,
so treat the definitions as shared with the other side.

## Files and state

- Every file is JSON with a `format_version`, a `kind` of `offer`, `answer` or `receipt`, and each list
  of points as one base64 string.
- An offer is valid for `--valid-for`. An answer is bound to the offer it answers by the offer's digest,
  and a receipt to its answer.

Each side keeps its secret in a local state file, named by `--state`. Both sides keep it until they
finish, side B too, since finishing with a receipt needs it. Do not send it. If you give a handshake up,
remove the file.

- The state file is created new, with mode 0600, so a pending handshake is never overwritten.
- A state file that others can read, or that is a link, is refused.
- It is opened once, without following a link, and what is checked is what is read.
- It is overwritten with zeros and removed when the handshake finishes, so an answer cannot be finished
  twice.
- A receipt is written before the state is removed, so a failed write loses nothing and the step can be
  run again.
- Secrets come from the operating system's random generator.

## Threat model

The parties are assumed **semi-honest**: they follow the protocol with their real lists, but may study
everything they receive. Against such a party the files reveal only what
[the table above](#what-each-side-learns) lists.

### What a party that chooses its inputs can learn

A party that chooses its inputs, even one that follows every step, can learn more, because the result
it is entitled to (a count, a total) is a function of what it put in:

- **Which customers are shared, from the count.** A party that sends one identifier it suspects, with
  enough padding to look like a list, learns from the count whether the other side holds it. Sending a
  few at a time, or comparing two handshakes whose lists differ by one identifier, does the same.
- **Which customers are shared, from a sum.** Side B decides the value of each of its identifiers. If it
  gives the identifier at position `i` the value 2^i (up to about 40 identifiers in a handshake), the
  total it reads is a number whose bits are the shared ones. Distinctive values do the same by subset
  sum, even for a party that sends real values. Side B then knows which of its customers side A holds.
- **A single value.** Side A cannot read a total: only side B's key opens it. A malicious A can still
  add any subset of B's encrypted values, a single one included, and write the result into a receipt,
  which B then decrypts. B learns that customer's value, and A learns it only if B tells A the total.
  Do not share the decrypted total with A, or answer with `--no-sum`.

Padding hides the size of a list and nothing else: it does not limit probing. The minimum overlap does
not either: it decides what a tool shows and what a receipt carries, and a party that reads the files or
runs its own client is not bound by it.

### What the protocol does protect

A file names no identifier and holds no hash that can be tested against a guess. So a party cannot
learn about a customer it did not already suspect or hold by studying the files alone: probing needs
the name of each customer asked about. Treat the count, and with a sum the total, as information about
the other side's customers that a counterparty can aim at identifiers it chooses. Run a handshake only
with a party you would trust with the answer to that question about any customer it can name.

### Other things a malicious party can do

- Send an answer or a receipt that is not what it claims. A point that is not a valid encoding, the
  identity point, a repeated point, a list of the wrong length and a sum that does not decrypt are
  refused. A count in a receipt is the starter's word.
- Run a client that ignores the minimum overlap, as above.

### How files from the other side are read

Files read from the other side are untrusted.

- A file is read with a size cap: 640 MiB, and at most 4,194,304 identifiers in a list, padding
  included.
- Every field is checked before use.
- Text from a file is shown only if it is short and holds no control characters, no line or paragraph
  separator and no invisible format character (a bidirectional override, a zero-width character).
- A step has a deadline (`--deadline`).
- A refusal is an error message and a non-zero exit status, never a crash.

| Exit status | Meaning |
|-------------|---------|
| 2 | A usage or input error: an option that is wrong or out of range, a column that is not there, a value that is not a number or is over the sum's bound on its own |
| 1 | The run failed: a warehouse that cannot be reached, a table or file that is missing, a file or state that is refused, or a total over the bound |

## Cost

Each step's time is dominated by one group multiplication per identifier, spread over the CPUs.
[Performance](../performance.md#private-data-handshake) gives the time of each step at 100,000 and
1,000,000 identifiers per side. `KONSTRUCT_HANDSHAKE_THREADS` sets the number of threads.

## Python

```python
from konstruct import Project

project = Project('.')
offer = project.handshake_start('customer', 'email', 'offer.kh', sum='revenue')
answer = project.handshake_answer('offer.kh', 'answer.kh')
result = project.handshake_finish('answer.kh', receipt='receipt.kh')
print(result.count)
```

Each result has `text()`, `str()` and `to_dict()`, as the CLI's `--json` prints it, with the same
`format_version`. There is no MCP tool: the files are an exchange between people, and a tool that read
customer data on an agent's request would invert that.

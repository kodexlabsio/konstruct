# Private Data Handshake

Two organisations that consider a data partnership, or two business units under different controls, often want to know the same three things before they share anything: how many customers they have in common, what those customers are worth to one of them, and whether their definitions of a customer, an active user or revenue agree. `konstruct handshake` answers them with three files that travel over any channel (an email attachment, a shared bucket, a pull request), without a third party and without either side's customer list leaving its machine. It limits what a party that follows the protocol learns; it does not hide which customers are shared from a party that chooses what it sends (see [Threat Model](#threat-model)).

```bash
konstruct handshake start --entity customer --key email --sum revenue -o offer.kh   # side A
konstruct handshake answer offer.kh -o answer.kh                                    # side B
konstruct handshake finish answer.kh -o receipt.kh                                  # side A
konstruct handshake finish receipt.kh                                               # side B
```

Each step prints what its file reveals. Side A learns how many customers both sides hold. Side B learns the same count, if A sends the receipt, and the total of its own `revenue` over those customers. A party that follows the protocol and sends its real list learns no more than that: not who the shared customers are, and nothing about a customer the other does not hold. A party that picks what it sends can learn more, as the threat model below sets out.

## How It Works

The protocol is private set intersection by commutative blinding on the ristretto255 group, with an optional sum over the overlap in additive ElGamal. All of the work is done by the native core.

1. **Start.** Side A normalises each identifier (an email address, say), hashes it to a point of the group and multiplies the point by a secret scalar `a` that only A holds. The list is padded with random points, shuffled and written as the offer. A point is a hash of an identifier multiplied by a secret, so a guessed identifier cannot be checked against it: hashing every address in a dictionary gives nothing to look up.
2. **Answer.** Side B multiplies each point of the offer by its own secret `b` and shuffles them, and sends its own identifiers multiplied by `b`, padded and shuffled. With a sum, each of B's identifiers carries its value encrypted under a key that only B holds.
3. **Finish.** Side A multiplies B's points by `a`. An identifier held by both sides is then the point `ab` times its hash on both lists, so the number of points that appear twice is the size of the overlap, and A learns nothing else from the lists themselves, because they are shuffled and a point says nothing of its identifier. A adds the ciphertexts of the shared identifiers, makes the total fresh with new randomness and writes it into a receipt, which tells B the count and carries the encrypted total. Only B's key opens it.

The sum is therefore of the values the answerer holds, and the answerer reads it. To learn what the overlap is worth to side A as well, run a second handshake with the roles swapped.

## What Each Side Learns

These are what a party that follows the protocol, with its real list, learns.

| | Side A (started) | Side B (answered) |
|---|---|---|
| Size of the other's list | B's list to the nearest `--pad` | A's list to the nearest `--pad` |
| Size of the overlap | Always in what its files hold; its tool shows it if at least `--min-overlap` | Only if A writes a receipt |
| Which customers are shared | No | No |
| Total of B's values over the overlap | No | Yes, with a receipt |
| Any single value of the other side | No | No |
| Whether the definitions agree | Yes | Yes |

A file holds no identifier, no hash of an identifier and no value in the clear, and the order of a list says nothing of the order of the rows it was read from. Nothing here is a guarantee against a party that chooses its inputs: see the threat model.

## The Data

Konstruct needs to know which column identifies a customer and which holds the value. It reads them from the project's ontology and definitions, or from names it is given, so that it works on any SQL project and needs no dbt.

| | |
|---|---|
| Ontology | `--entity customer --key email` finds the entity `customer` in the ontology (see [The Ontology](ontology.md)) and its column named `email`. `--sum revenue` (or, when answering, the offer's metric) finds the metric in the same relation |
| Plain names | `--table customers --column email`, and `--sum-column revenue` when answering, with `--warehouse` naming a DuckDB file or a `postgresql://` URL (by default, the project's own warehouse) |
| A file | `--file crm.csv --column email`, or a `.tsv` or `.parquet` file |

The rows are read with a single read-only query. A row with a null identifier is dropped; a null value counts as zero; rows that share an identifier are merged, their values added. The metric must be a column of the relation that holds the key; for a metric held elsewhere, point `--table` at a relation that holds both, or name the column.

### How Identifiers Are Written

Two parties intersect only on what they write alike. `--normalise` names the rule, and the answerer follows the offer's; one that differs is refused.

| Rule | What it does |
|---|---|
| `text` | Trims, collapses white space and lower-cases. The default |
| `exact` | Uses the value as it is |
| `email` | `text`, one `@`, a domain with a dot. The default for a key named for an email address |
| `email+plus`, `email+dots`, `email+plus+dots` | Also drops a `+tag`, and the dots of the local part with `googlemail.com` read as `gmail.com`. These merge addresses that can be different people, so they are opt-in |
| `phone`, `phone:44` | E.164 digits. A number without `+` or `00` needs a country code (`phone:44`) |

A row that is not of its kind (an email without an `@`) is left out and counted in the step's output.

## Sizes, Padding and the Minimum Overlap

`--pad N` rounds each list up to a multiple of `N` (default 1000) with random points that match nothing, so the exact size of a list is not shown, only its bucket. A larger `N` hides more.

`--min-overlap N` (default 10) controls what each side's tool shows and what the receipt tells the other side. It does not protect anything from the side that holds the files. Side A's state and side B's answer always determine the size of the overlap, and a person who reads them, or edits the minimum in them, learns it. Below the minimum, side A's tool says only that the overlap is too small, and a receipt carries no count and no total, so the other side learns nothing from it. Each side states its minimum, and the larger of the two applies. An offer smaller than the answerer's minimum is refused before any work, because it could never produce a result that is shown.

## Sums and Their Bound

A sum needs additive encryption. Konstruct uses exponential ElGamal on ristretto255: a value `v` is encrypted as a pair of points, pairs add, and reading a total back is a discrete logarithm that is only feasible for a small number. The total of the values is therefore limited to **2^40 - 1** (1,099,511,627,775) in the unit of the values, and found by baby-step giant-step in about a second.

Values are scaled to whole units first: `--scale N` (default 2) keeps `N` decimal places, so the bound is about 11 billion currency units at two places and 1.1 trillion at none. Values are rounded half to even, must not be negative, and the answerer refuses, before encrypting anything, a total of all its values past the bound, so a sum that cannot be read back is never produced. A value of more than the bound is refused when the rows are read. Use a lower `--scale` for larger totals.

## Definitions

When both sides resolve the entity and the metric through their ontology, each file carries a SHA-256 digest of each definition it states: `entity.definition`, `metric.definition`, `metric.unit`, `metric.currency`, `metric.aggregation`, `metric.grain`, `metric.filters` and `metric.formula`, each over its normalised wording. The answer and the result list each as `agree`, `differ`, `only you state it` or `only they state it`. Only equality can be read from a digest, but a short wording (a currency code) can be guessed from it, so treat the definitions as shared with the other side.

## Files and State

Every file is JSON with a `format_version`, a `kind` of `offer`, `answer` or `receipt`, and each list of points as one base64 string. An offer is valid for `--valid-for` (default 7 days, at most 31). An answer is bound to the offer it answers by the offer's digest, and a receipt to its answer.

Each side keeps its secret in a local state file that `--state` names (default `konstruct-handshake.state`). It is created new, so a pending handshake is never overwritten, with mode 0600; a state that others can read, or that is a link, is refused; and it is overwritten with zeros and removed when the handshake finishes, so an answer cannot be finished twice. Both sides keep it until they finish, side B too: finishing with a receipt needs it. Do not send it. A receipt is written before the state is removed, so a failed write loses nothing and the step can be run again. The state is opened once, without following a link, and what is checked is what is read. If you give a handshake up, remove the file. Secrets come from the operating system's random generator.

## Threat Model

The parties are assumed **semi-honest**: they follow the protocol with their real lists but may study everything they receive. Against such a party the files reveal only what the table above lists.

A party that **chooses its inputs**, even one that follows every step of the protocol, can learn more, because the result it is entitled to (a count, a total) is a function of what it put in:

- **Which customers are shared.** A party that sends one identifier it suspects, with enough padding to look like a list, learns from the count whether the other side holds it. Sending a few at a time, or comparing two handshakes whose lists differ by one identifier, does the same. This is the count turned into a name, one identifier at a time.
- **Which customers are shared, from a sum.** Side B decides the value of each of its identifiers. If it gives the identifier at position `i` the value 2^i (up to about 40 identifiers in a handshake), the total it reads is a number whose bits are the shared ones. Distinctive values do the same by subset sum even for a party that sends real values. Side B then knows which of its customers side A holds.
- **A single value.** Side A cannot read a total: only side B's key opens it. A malicious A can still add any subset of B's ciphertexts, a single one included, and write the result into a receipt, which B then decrypts. B learns that customer's value, and A learns it only if B tells A the total it decrypted. Do not share the decrypted total with A, or answer with `--no-sum`.

**Padding does not limit probing.** It hides the size of a list, nothing else. The minimum overlap does not either: it decides what a tool shows and what a receipt carries, and a party that reads the files or runs its own client is not bound by it.

What the protocol does give: a file names no identifier, and holds no hash that can be tested against a guess, so a party cannot learn a customer it did not already suspect or hold by studying the files alone. Probing needs the name of each customer to be asked about. Treat the count, and with a sum the total, as information about the other side's customers that a counterparty who wants to can aim at chosen identifiers. Run a handshake only with a party that you would trust with the answer to that question about any customer it can name.

Other things a malicious party can do:

- It can send an answer or a receipt that is not what it claims. A point that is not a valid encoding, the identity point, a repeated point, a list of the wrong length and a sum that does not decrypt are refused. A count in a receipt is the starter's word.
- It can run a client that ignores the minimum overlap, as above.

Files read from the other side are untrusted. A file is read with a size cap (640 MiB, and at most 4,194,304 identifiers, padding included, in a list), every field is checked before use, text from a file is shown only if it is short and holds no control characters, a step has a deadline (`--deadline`, default one hour), and a refusal is an error message and a non-zero exit status, never a crash. Exit status 2 means a usage or input error: an option that is wrong or out of range, a column that is not there, a value that is not a number or is over the sum's bound on its own. Exit status 1 means the run failed: a warehouse that cannot be reached, a table or file that is missing, a file or state that is refused, or a total over the bound.

## Cost

A step is dominated by one multiplication of the group per identifier, spread over the CPUs. See [Performance](../performance.md#private-data-handshake) for the time of each step at 100,000 and 1,000,000 identifiers per side. `KONSTRUCT_HANDSHAKE_THREADS` sets the threads.

## Python

```python
from konstruct import Project

project = Project('.')
offer = project.handshake_start('customer', 'email', 'offer.kh', sum='revenue')
answer = project.handshake_answer('offer.kh', 'answer.kh')
result = project.handshake_finish('answer.kh', receipt='receipt.kh')
print(result.count)
```

Each result has `text()`, `str()` and `to_dict()`, as the CLI's `--json` prints it, with the same `format_version`. There is no MCP tool: the files are an exchange between people, and a tool that read customer data on an agent's request would be the wrong way round.

# Collateral pledge check

Two lenders to the same borrower can each hold a lien on the same asset: a vehicle on two floor plans,
an invoice sold twice, a machine or a GPU pledged to two facilities. `konstruct pledge` tells two
lenders how many of their pledged assets are the same, and how much each advanced against them, while
neither lender shows the other its collateral schedule. Each step writes one file, sent over any
channel, and the last one writes a receipt that both lenders sign and anyone can check.

Both lenders run Konstruct, each on its own machine with its own schedule. Neither needs the other's
data, a third party or a shared server.

```bash
# Lender A: an offer, from its schedule, naming the key it will sign the receipt with.
konstruct pledge offer book-a.csv --key vin --advanced advanced --borrower "Borrower B-1" \
    --sign-key a.key -o offer.kp
# Lender B: an answer, from its own schedule.
konstruct pledge answer offer.kp book-b.csv --key vin --advanced advanced -o answer.kp
# Lender A: the count, and a receipt signed with its key.
konstruct pledge finish answer.kp --sign-key a.key -o receipt.kp
# Lender B: its own total over the shared assets, and the receipt countersigned.
konstruct pledge finish receipt.kp --sign-key b.key -o receipt.kp
# Anyone: the receipt's id and both signatures, each pinned to its role.
konstruct pledge verify receipt.kp --starter-key A_KEY --answerer-key B_KEY
```

On two synthetic books of 1,000 vehicles, with 400 of lender A's VINs also in lender B's book, lender
A's finish prints:

```text
Pledge result
400 of their assets share a key with your schedule (by kind of key: vin 400).
Receipt written to receipt.kp, signed by key d04ab232742bb4ab3a1368bd4615e4e6d0224ab71a016baf8520a332c9778737.
```

Lender B's finish prints the same count and `You advanced 15110743.98 against them.`

## What each lender learns

| | Lender A (offered) | Lender B (answered) |
|---|---|---|
| Size of the other's schedule | B's assets, to the nearest `--pad` | A's keys, to the nearest `--pad` |
| How many of B's assets are shared | Yes, unless below `--min-overlap` | Yes, from the receipt |
| For each shared asset, which kinds of key matched | Yes | Counts by kind only, each withheld below `--min-overlap` |
| B's total advanced against the shared assets | No | Yes, from the receipt |
| Which of A's own assets are shared | Only with consent from both | No |
| A's total advanced against them | Only with consent from both | No |
| Any VIN, invoice or serial of the other | No | No |

A file holds no VIN, invoice number, serial, amount or hash of one in the clear. A total is learned by
the lender whose amounts it adds. For both totals, run the check twice, once in each direction.

## Write a schedule

A schedule is a CSV, TSV or Parquet file with one row per asset. Every column is read as text, so an
invoice number or a debtor id keeps its leading zeros. `konstruct pledge check` reads a schedule
locally, as the offer and the answer would, and sends nothing:

```bash
konstruct pledge check book.csv --key vin --advanced advanced --kind vehicle
```

It lists each key refused, with the reason, each VIN whose check digit is wrong, and each key that two
rows name. It exits 1 when a key is refused or repeated.

### Keys

An asset is known by one or more keys. `--key KIND` reads the key from the columns named as its fields;
`--key KIND=COLUMNS` names the columns.

| Kind | Fields | How the fields are compared |
|---|---|---|
| `vin` | `vin` | 17 letters and digits in upper case, with spaces and hyphens dropped. I, O and Q are refused. A VIN made for North America (starting 1 to 5) has its check digit tested |
| `invoice` | `debtor`, `number`, `amount`, `date` | A fingerprint of all four fields |
| `invoice-number` | `debtor`, `number` | The debtor and invoice number alone |
| `invoice-amount` | `debtor`, `amount`, `date` | The debtor, amount and date, for invoices renumbered by a factor |
| `equipment` | `manufacturer`, `serial` | Letters and digits of each, in upper case |
| `generic` | `id` | Trimmed, white space collapsed, lower case. For GPU serials, asset tags and any other identifier |

How invoice fields are written:

- A debtor is its letters and digits in upper case.
- An invoice number is its runs of letters and digits, upper case, with the leading zeros of each run of
  digits dropped: `INV-000123`, `inv 123` and `INV/0123` are one number.
- An amount is a decimal, with commas between thousands allowed, in minor units (two places): `1,234.50`
  and `1234.5` are one amount.
- A date is written year first (`2026-03-01`, `2026/3/1`, `2026.03.01`, `20260301`, with or without a
  time). A date written day or month first is refused, since `01/03/2026` is a different day in
  different countries.

### Several keys for one asset

Give `--key` once for each kind, as `--key vin --key generic=tag`. An asset is shared when any one of
its keys is in the other schedule, and it is counted once, however many keys match. The result also
counts, for each kind of key, the shared assets that match on it.

Only the kinds both schedules name are compared. An answer to an offer with no kind in common is
refused.

### Kinds of asset

`--kind vehicle`, `invoice`, `equipment` or `other` sets the kind of every asset, and `--kind-column`
reads it from a column. A key applies only to assets of its kind (`vin` to vehicles, the invoice keys to
invoices, `equipment` to equipment), and `generic` to every kind. With neither option, every key
applies to every row.

### What is left out

- A key that is refused (a VIN of 16 characters, an amount that is not a number) is reported with its
  row and reason, and left out. The asset is still matched on its other keys. A reason does not repeat
  what the cell held.
- A key whose fields are all blank is one the row does not give: it is left out without being refused,
  so a schedule of several keys whose rows give some of them is clean. A key with only some of its
  fields given is refused.
- A VIN with a wrong check digit is reported as a warning and matched as written.
- A key named on two rows of one schedule is kept on its first row and reported on the second.
- A row left with no key is counted and left out.
- An amount advanced must not be negative.

## Consent to reveal matches

Without consent, lender A learns a count and lender B learns its own total. With consent, lender A also
learns which of its own assets are shared, and its own total against them:

```bash
konstruct pledge offer book-a.csv --key vin --advanced advanced --reveal-matches -o offer.kp
konstruct pledge answer offer.kp book-b.csv --key vin --advanced advanced --reveal-matches -o answer.kp
```

- Both lenders must give `--reveal-matches`. Lender B's answer without it gives lender A the count only.
  An answer with it to an offer that does not ask is refused.
- The receipt records the consent and how many of lender A's assets are shared, under both signatures.
- Lender B learns nothing more about lender A's assets either way.
- Lender A's list rests on lender B having answered as the protocol says: an answerer that consents
  and then shuffles its answer gives lender A the right count with the wrong rows.
- Lender B's consent binds only a lender A that runs the protocol as written. A lender A that blinds
  each of its keys with a different secret learns which of its own rows are shared without consent
  (see the [threat model](#threat-model)).

Without consent, a lender learns only counts by kind of key and a total, which is what a credit
committee needs to size a shared exposure and decide whether to ask the borrower. The rows are the
borrower's information about its own collateral, so naming them takes both lenders' agreement, recorded
where a court can read it.

## Several lenders

To check one schedule against several lenders, name each with `--counterparty` and a directory with
`--round`. Each pair is a separate check with its own secret:

```bash
konstruct pledge offer book.csv --key vin --reveal-matches \
    --counterparty "Lender B" --counterparty "Lender C" --round round/
konstruct pledge finish --round round/ --sign-key a.key
```

- The offer step writes `round/lender-b.offer.kp`, `round/lender-c.offer.kp`, a state file for each and
  `round/round.json`, the index, with mode 0600. Every offer names the key of `--sign-key`.
- The directory is created readable by its owner alone. A directory, or a link to one, that others can
  write to is refused, and the index and summary are written new and put in place without following a
  link.
- Each lender's answer goes beside its offer as `NAME.answer.kp`.
- `finish --round` finishes every answer that has come back, writes and signs `NAME.receipt.kp`, and
  leaves the others pending, to finish later.
- The summary (also in `round/summary.json`) gives each lender's count. With every lender's consent it
  lists each of your shared rows with the lenders that hold it, so an asset pledged to two others shows.

## Receipts

The receipt is JSON. It holds the offer's id, the digests of the offer and the answer, lender A's
public key, the borrower, both facilities, the kinds of key, the minimum overlap, the count and the
counts by kind, the consent and lender A's count, a commitment to each lender's schedule, lender B's
total encrypted for lender B, the receipt's id (the SHA-256 of all of these) and the signatures.

- Lender A names its public key in the offer (`offer --sign-key`) and signs the receipt with the same
  key (`finish --sign-key`); a finish with another key is refused.
- Lender B's finish countersigns, with `--sign-key` and `-o`, only a receipt that the key the offer
  named signed. It checks every fact it can against what it sent: the borrower, the facilities, the
  kinds of key, the consent, both commitments, the threshold (the larger of the two minimum overlaps),
  a count no larger than the assets it sent and at least the threshold, and counts by kind that add up
  to at least the count. The count itself and the encrypted total rest on lender A, who computed them
  from its secret. A receipt that is refused leaves lender B's state, so the right receipt can still be
  finished.
- Each signature is made in a domain of its own role, so a starter's signature never reads as an
  answerer's.
- Keys are ed25519, given as 64 hexadecimal digits, a PKCS#8 PEM file or 32 raw bytes. Konstruct
  generates and stores none.
- `konstruct pledge verify` checks the receipt's form, its id, that the two commitments differ, each
  signature in its role, and that lender A signed with the key its offer named. `--starter-key` and
  `--answerer-key` pin the key each role must have signed with. It exits 1 when any check fails.
- A receipt is read only if it is at most 64 KiB and its bytes are exactly the text Konstruct writes for
  it: a field repeated, unknown, moved or spaced otherwise is refused, so no two files read as one
  receipt.

### Commitments to the schedules

Each lender's step prints a commitment to the schedule file it read and an *opening*, a random value
that only that lender keeps. The receipt carries both commitments. Later, a lender shows which schedule
it used by giving the file, how it read it and its opening:

```bash
konstruct pledge verify receipt.kp --schedule book-a.csv --key vin --advanced advanced --kind vehicle \
    --opening HEX
```

The commitment is a SHA-256 of the lender's role, the offer's id, the opening, the digest of the
file's bytes and how it was read: the keys and their columns, the kind of asset or its column, the
column of the amounts and their scale. It says nothing of the file until it is opened, and the same file
read with another key's column or another scale is another commitment. The file is read once, and the
bytes the commitment is made of are the bytes the keys are read from.

## How it works

The check is the [private data handshake](handshake.md) applied to assets:

1. **Offer.** Lender A normalises each key, hashes it to a point of the ristretto255 group and
   multiplies the point by a secret scalar `a`. The points are padded with random points, shuffled and
   written as the offer.
2. **Answer.** Lender B multiplies each point of the offer by its secret `b`. It writes each of its
   assets as a group of points, one for each kind of key compared, each multiplied by `b` (a missing key
   is a random point), with its amount advanced encrypted under a key only it holds. The assets are
   padded and shuffled as groups.
3. **Finish.** Lender A multiplies lender B's points by `a`. A key both lenders hold is now the same
   point on both sides. An asset of lender B is shared when any of its points is in lender A's set. Lender
   A adds the encrypted amounts of the shared assets, refreshes the total with new randomness and writes
   it into the receipt, which only lender B's key opens.

With consent, lender B returns lender A's points in the offer's order, so lender A matches them to its
own rows.

The sum is additive ElGamal on ristretto255, as in the handshake. A total is at most 2^40 - 1 in minor
units, about 11 billion at two decimal places. Lender B's answer refuses a schedule whose amounts add up
to more before it encrypts anything. `--scale N` sets the decimal places.

## Threat model

Both lenders are assumed to follow the protocol with their real schedules. A lender that chooses what it
sends can learn more, as with the handshake:

- **One asset, from the count.** A lender that offers a single VIN it suspects, padded to look like a
  schedule, learns from the count whether the other lender holds it. The minimum overlap does not stop
  this, since lender A's state and lender B's answer determine the count.
- **Which assets, from a sum.** Lender B chooses its own amounts. Amounts chosen to separate a total, or
  a lender A that adds a single encrypted amount, can tell lender B which of its assets are shared, or
  one asset's amount. Keep the total you decrypt to yourself if the other lender could have chosen
  which amounts it added, or answer with `--no-sum`.
- **A count by kind.** Lender A learns which kinds of key matched for each shared asset of lender B.
  The receipt withholds a kind's count below the minimum overlap, as it withholds the total.
- **Which of its own rows, without consent.** Lender A's offer is its keys, each multiplied by its
  secret. A lender A that multiplies each key by a different secret, and keeps which is which, can tell
  from lender B's blinded offer which of its own keys lender B holds, whether lender B consented to
  reveal matches or not. Consent binds a lender A that runs the protocol as written.
- **Which assets, from the total and the count.** Lender B learns its total over the shared assets and
  their count. In a small book, few subsets of its own amounts give that count and that total, so lender
  B may work out which of its assets are shared. With amounts that differ widely, one subset may be the
  only one. A larger `--min-overlap` leaves more subsets of the right size but does not rule this out;
  an offer made with `--no-sum` does, since lender B then learns no total.

Run a check with a lender you would tell, for any asset it can name, whether you hold it. A file is no
help to a party that does not already know an identifier: it holds nothing to test a guess against.

A receipt shows what both lenders signed. It does not show that either used its whole schedule. The
commitments bind a lender that runs Konstruct as released to the file it read and how it read it, and
let it show that file later, to a court or an auditor. A lender that runs modified code can commit to
any file, so a commitment shows which schedule a lender says it used, not that it used it.

### How files from the other lender are read

- An offer or answer is read with a size cap of 640 MiB and at most 4,194,304 points in a list,
  padding included, and a receipt with a cap of 64 KiB.
- Every file, the schedule included, is opened without following a link and read only if it is a
  regular file: a device or a named pipe is refused at once. The step's deadline bounds the read.
- A label from the other lender (a borrower or a facility) is refused if it holds a control character, a
  line or paragraph separator, or an invisible format character (a bidirectional override, a zero-width
  character, a tag), any of which could change what a terminal shows. A time past the year 9999 is
  refused.
- Every point is checked: an invalid encoding, the identity point and a repeated point are refused.
- An answer is bound to its offer by the offer's digest, and a receipt to both. A receipt whose facts
  differ from what lender B sent (another borrower, another kind of key, another commitment) is
  refused.
- The secret is kept in a state file (`--state`, default `konstruct-pledge.state`) created new with mode
  0600, opened without following a link, and overwritten and removed when the lender finishes. Lender
  B, if no receipt comes, removes its own.

## Options

| Option | Steps | Effect |
|---|---|---|
| `--key KIND[=COLUMNS]` | check, offer, answer, verify | A key each asset is known by; repeat for several |
| `--advanced COLUMN` | check, offer, answer, verify | The amount advanced against each asset |
| `--kind KIND`, `--kind-column COLUMN` | check, offer, answer, verify | The kind of every asset, or the column that gives it |
| `--scale N` | check, offer, answer, verify | Decimal places kept of each amount (default 2) |
| `--borrower NAME` | offer | The borrower, as both lenders name it, written into the receipt |
| `--facility NAME` | offer, answer | Your facility, written into the receipt |
| `--no-sum` | offer, answer | Ask for no amounts, or send none |
| `--reveal-matches` | offer, answer | Consent to lender A learning which of its own assets are shared |
| `--pad N` | offer, answer | Round the number of keys or assets up to a multiple of N (default 100; for an answer, the offer's, but at least 100 and at most 10,000) |
| `--min-overlap N` | offer, answer | Withhold a count smaller than N (default 1); the larger of the two lenders' applies |
| `--valid-for TIME` | offer | How long the offer can be answered: `7d`, `12h`, `30m` (default 7 days, at most 31) |
| `--counterparty NAME`, `--round DIR` | offer, finish | Check with several lenders, one pair at a time |
| `--sign-key FILE` | offer, finish | The ed25519 key that signs the receipt; the offer names its public key, and lender A finishes with the same key |
| `--starter-key KEY`, `--answerer-key KEY` | verify | The key each role must have signed with: 64 hexadecimal digits or a PEM file |
| `--schedule FILE`, `--opening HEX` | verify | Check a schedule, read with the `--key`, `--advanced`, `--kind` or `--kind-column` and `--scale` it was used with, against its commitment |
| `--state FILE` | offer, answer, finish | Where this lender keeps its secret (default `konstruct-pledge.state`) |
| `--deadline SECONDS` | offer, answer, finish | The longest a step may take (default 3600) |
| `-o/--output FILE` | offer, answer, finish | The file to write (default `offer.kp` or `answer.kp`); when finishing, the receipt |
| `--json` | every step | Print the result as JSON |

| Exit status | Meaning |
|---|---|
| 0 | The step ran; for `check`, no key was refused or repeated; for `verify`, every check holds |
| 1 | The step failed (a file or state that is refused, expired or for another check, a total over the bound), `check` found a refused or repeated key, or `verify` found a check that fails |
| 2 | A usage or input error: an option that is wrong or out of range, a column that is not there, an unknown kind of key or an amount that is not a number |

## Cost

On two synthetic books of 70,000 vehicles each, the whole check takes about 5 seconds on 4 CPUs, and
the answer, the largest file, is 12 MB ([Performance](../performance.md#collateral-pledge-check)).
`KONSTRUCT_HANDSHAKE_THREADS` sets the number of threads.

## Python and MCP

```python
from konstruct import Project
from konstruct.analysis.pledge import Schedule

project = Project('.')
book = Schedule('book.csv', ['vin'], advanced='advanced', kind='vehicle')
project.pledge_offer(book, 'offer.kp', sign_key='a.key', borrower='Borrower B-1')
# ... the other lender answers ...
result = project.pledge_finish('answer.kp', receipt='receipt.kp', sign_key='a.key')
print(result.count, result.by_kind)
```

`pledge_check`, `pledge_answer` and `pledge_verify` are the other steps. Each result has `text()`,
`str()` and `to_dict()`, as the CLI's `--json` prints it.

The MCP tools `pledge_check` and `pledge_verify` read a schedule and check a receipt, each a file inside
the project; a path that leads out of it, through a link or otherwise, is refused. The offer, answer and
finish steps have no MCP tool: they keep a secret and send a file to another organisation, which a
person decides to do.

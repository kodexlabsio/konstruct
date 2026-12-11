# `konstruct attest`: a signed ledger of agent runs

`konstruct attest` gathers a period's runs of `konstruct ask`, `konstruct crew` and `konstruct agent`
into one ledger, signed with a key you hold. For each run it records how many numbers were stated, how
many Konstruct traced to a query it computed, how many the answer guard refused, and which claims the
Auditor passed or struck. Anyone with your public key checks the ledger's form, totals and signature
without the run records, and draws a sample of runs whose numbers and the cells they were computed
from are opened against the signed ledger.

Every measure is counted from the run's own receipt. None is estimated.

```bash
# The quarter's runs, measured and signed.
konstruct attest build --from 2026-10-01 --to 2026-12-31 --sign-key ledger.key
# Anyone: the ledger's form, totals, Merkle root and signature.
konstruct attest verify konstruct-out/attest/ledger.json --public-key KEY
# The relying party, after it receives the ledger: a sample drawn from a seed it chooses.
konstruct attest sample ledger.json --size 25 --seed "audit committee, January 2027"
# Anyone: the sample, against that seed and the signed ledger it was drawn from.
konstruct attest verify sample.json --public-key KEY --seed "audit committee, January 2027" --ledger ledger.json
```

After one crew run and two asks, one of which wrote a number by hand, the build prints:

```text
Attest ledger
Period 2026-12-10 to 2026-12-12, made 2026-12-11T09:25:25.043184Z.
Run records found: 3; in the ledger: 3 (2 ask, 1 crew, 0 agent); outside the period: 0; left out: 0.
Numbers stated: 4; traced to a computed query: 2 (50.00%); refused by the answer guard: 2 (50.00%).
Claims the Auditor passed: 2; struck: 1 (33.33%).
Money at stake in the numbers stated: 4679.52.
Runs resting on a definition changed since: 0.

Signed ledger written to konstruct-out/attest/ledger.json (id dc79ef65...).
```

## Run records

Each run of `ask`, `crew` and `agent` writes a run record to `konstruct-out/runs/`, readable by its
owner alone. `ask.json`, `crew.json` and `agent.json` hold the latest run only; the run records keep
every run. From Python, a run given another output folder (`out=`) writes its record to `runs/`
in that folder.

- The file name is the time of issue, the kind of run and a random suffix, as
  `20261211T075414536891Z-crew-1f2e3d4c.json`. Each record is written as a new file in a folder
  readable by its owner alone, and never through a link.
- A record holds the kind, the moment it was issued (UTC, with six digits of the second), the run's
  receipt as the command wrote it with secrets taken out (the redaction `konstruct crew` applies, to
  every text and key), its measured part, and digests that seal both.
- The measured part is what the measures are computed from: the status, each number stated with
  the result it read, the cells of those results the number's reference names, the definitions
  they follow, a SHA-256 of each refused number, and each claim's verdict.
- A crew record holds `crew.json` without the transcript of turns.
- Each definition a result cites carries the fact it is pinned to (`term:<node id>`) and the digest
  of the definition when the run read it.

A record is checked when it is read: its receipt must give its measured part and both digests. One
that does not is left out of the ledger as `malformed`. A record that cannot be written does not
stop the run: the reason is written to standard error and the run's other outputs stand.

## Build a ledger

```bash
konstruct attest build --from 2026-10-01 --to 2026-12-31 --sign-key ledger.key
konstruct attest build --from 2026-10-01 --to 2026-12-31 --receipts archive/runs/ --json
```

| Option | Default | Effect |
|--------|---------|--------|
| `--from DAY`, `--to DAY` | required | The period, in days written `YYYY-MM-DD`, both included |
| `--receipts DIR` | `konstruct-out/runs/` | A directory of run records, or one record. Repeat for several |
| `--sign-key FILE` | | Sign with the ed25519 key in `FILE` (64 hexadecimal digits, a PKCS#8 PEM or 32 raw bytes) and write the ledger. Konstruct generates and keeps no key |
| `-o FILE`, `--output FILE` | `konstruct-out/attest/ledger.json` | Where the signed ledger is written |
| `--deadline SECONDS` | 3600 | The most time reading the files may take |
| `--json` | | Print the ledger's head and runs as JSON |

Without `--sign-key` the build measures the period, prints it and writes nothing.

| Exit status | When |
|-------------|------|
| 0 | The ledger was written, or measured without a key |
| 1 | A path named is a link, or a file could not be read or written |
| 2 | A usage error: a day, a key that cannot be read, or no run records |

### What each run measures

| Measure | `ask` | `crew` |
|---------|-------|--------|
| Numbers stated | Each number in the answer, and each the guard refused | Each number in every claim of the reports and the briefing, and each the guard refused |
| Traced | A number whose reference, evaluated over the cells of its results, renders to the text the run stated | The same |
| Refused | The guard's refusals of the last round | Each `[not verified: ...]` reason of a struck claim |
| Claims passed, struck | None | Each claim the Auditor passed, and each it struck |
| Definitions | Those of the results the answer cites | Those of the results the claims cite |
| Money at stake | The traced numbers that read a result whose definition is in a currency, those the guard formats as a percentage left out | The same |

A number is counted once per run by what it computes: a number restated in the briefing of a crew
run, or written twice in an answer, counts once, as does a refusal repeated and a claim the Auditor
judged twice. A run of `konstruct agent` states no numbers in prose. Its measures are the
definitions its results cite.

One number's amount counts for at most 10²² (`stake` is written in units and cents): a larger
amount is counted at that bound, the run is kept, and the ledger's `capped` total says how many
were.

The period's totals are the sums of the runs' measures. The rates are traced over stated, refused
over stated and struck over claims judged, each to four decimal places, or none when nothing was
stated or judged.

### Files found and left out

The ledger counts every `.json` file found, and accounts for each: in the period, outside it, or left
out with one of these codes.

| Code | The file | Its SHA-256 in the ledger |
|------|----------|---------------------------|
| `unreadable` | Could not be read | None |
| `link` | Is a link, which is not followed, or a file with more than one name | None |
| `not_regular` | Is a device, a pipe or any other file that is not a regular file | None |
| `too_large` | Is larger than 16 MiB | None |
| `malformed` | Is not a run record Konstruct wrote, or was changed since: not valid JSON, a key given twice or one Konstruct does not write, a label with Unicode format characters, or a receipt that does not give its digests | Given |
| `duplicate` | Holds the same record as another file found | Given |
| `late` | Is a record of the period issued after the ledger was made, while its files were read | Given |

The ledger's time of making is taken before its files are read, and a period may not begin after
it. A path named with `--receipts` that is itself a link is refused.

### Definitions changed since a run

With a built graph, the build compares each definition a run cited with the project's definition now,
by the same digest the crew's memory uses. The ledger lists each run that rests on a definition
changed or removed since, with the digest then and now, and counts the definitions cited without a
digest to compare (`unpinned`). `verify` recomputes the count from the runs, checks that each digest
then is the one its run cited, and repeats the comparison against the project as it is when you
check.

## Verify a ledger

```bash
konstruct attest verify ledger.json --public-key KEY
konstruct attest verify ledger.json --public-key KEY --receipts konstruct-out/runs/
```

| Check | What it establishes |
|-------|---------------------|
| `form` | The file is written exactly as Konstruct writes a ledger. Any other spacing, order or key is refused |
| `count` | The files found are those in the period, outside it and left out; the runs are those the head counts, in order of issue, each in the period |
| `totals` | The totals and rates are the sums of the runs' measures |
| `root` | The Merkle root is the tree's over the runs, with the totals and the money at stake at its top |
| `created` | No run was issued after the ledger was made, and the period does not begin after it |
| `drift` | The count of definitions without a digest is the runs', and each drift names a definition its run cited with that digest then |
| `id` | The id is the SHA-256 of the head |
| `signature` | The ed25519 signature is over the id, in the domain of attest ledgers |
| `signer` | With `--public-key`, the key pinned signed it |
| `receipts` | With `--receipts`, every run's record is found by its digest and gives the measures the ledger holds |
| `complete` | With `--receipts`, every file found in the folders given is accounted for, and no record of the period issued before the ledger was made is missing from it, whatever the ledger says of it |
| `excluded` | With `--receipts`, each file left out that is found is what its code says: a `malformed` file does not open, a `duplicate` repeats a run the ledger holds, a `late` record was issued after the ledger was made |

`complete` fails on a run of the period that the ledger leaves out, even when the ledger lists its
file as `malformed`, `duplicate` or `late`: the file is opened and measured again. It also fails on
a file found that cannot be dated and that the ledger does not account for. A record issued after
the ledger was made is reported and does not fail it. `complete` covers the folders given: a record
kept elsewhere is not seen.

| Option | Effect |
|--------|--------|
| `--public-key KEY` | The signer's public key, as 64 hexadecimal digits or a file holding them |
| `--receipts DIR` | Check every run against its record. Repeat for several directories |
| `--seed TEXT` | For a sample, check that it was drawn with this seed |
| `--ledger FILE` | For a sample, check that it was drawn from this ledger |
| `--allow-unpinned` | Exit 0 when every check holds but no key is pinned |

The JSON result's `trusted` is true when every check holds and the signer is the key pinned.

| Exit status | When |
|-------------|------|
| 0 | Every check holds and the signer is the key pinned |
| 1 | A check fails, or the file is a link or cannot be read |
| 2 | A usage error |
| 3 | Every check holds, but no `--public-key` pins the signer |

## Sample runs

```bash
konstruct attest sample ledger.json --size 25 --seed "audit committee, January 2027"
konstruct attest sample ledger.json --size 10 --by uniform --seed "audit committee, review 4"
```

The sample is drawn from the ledger's Merkle root and the seed, and anyone can draw it again. The
seed is chosen by the party that relies on the ledger, after it has received the signed ledger, or
taken from a public beacon published after the ledger was signed: a signer who knew the seed before
signing could choose which runs it draws. One key may sign several ledgers of the same period, so
the relying party checks the sample against the ledger it received, with `--ledger`, and the seed it
chose, with `--seed`.

The sample file holds the ledger's signed head, and for each run drawn its measured part and its
path to the root. The measured part opens the numbers the run stated, the cells of the results they
read, the definitions those follow and the claims' verdicts; the rest of the record (the question,
the SQL, the rows beyond those cells, the patches and the prose) stays behind its digest. With
`--full` the sample also holds each whole record.

| Option | Default | Effect |
|--------|---------|--------|
| `--size N` | required | Points of the money at stake, or runs, to draw (at most 1,000) |
| `--by value` | `value` | Monetary unit sampling: `N` evenly spaced points over the money at stake, from a start the seed draws, so a run is drawn in proportion to its stake |
| `--by uniform` | | `N` runs drawn at random, each equally likely |
| `--seed TEXT` | required | The relying party's own text, 16 to 256 bytes |
| `--full` | | Hold each whole record as well as its measured part |
| `--receipts DIR` | `konstruct-out/runs/` | Where the records of the runs drawn are read from |
| `-o FILE` | `konstruct-out/attest/sample.json` | Where the sample is written |

Sampling by value never draws a run with no money at stake: a run of `konstruct agent`, a run whose
numbers the guard all refused, or one whose numbers read no result in a currency. Pair a sample by
value with one drawn uniformly, which reaches every run.

`konstruct attest verify sample.json --public-key KEY --seed TEXT --ledger ledger.json` checks the
sample alone:

- the head's id and signature, and the signer;
- with `--ledger`, that the head is that ledger's, and with `--seed`, that the seed is that one;
- that the runs are those the seed and the root draw;
- for each run, that its measured part gives its digest and its measures, that its path climbs to
  the signed root and totals, and, with `--full`, that the whole record gives the same measured
  part.

## Use it from Python and MCP

```python
from konstruct import Project

project = Project('.')
ledger = project.attest_build('2026-10-01', '2026-12-31', sign_key='ledger.key')
checked = project.attest_verify(ledger.file, public_key=ledger.public_key)
drawn = project.attest_sample(ledger.file, 25, seed='audit committee, January 2027')
print(project.attest_verify(drawn.file, public_key=ledger.public_key, ledger=ledger.file).trusted)
```

The MCP server has two read-only tools. `attest_build` measures a period as the build does without a
key, and signs and writes nothing; without `receipts` it reads the project's `konstruct-out/runs/`.
`attest_verify` checks a ledger or a sample. Both read only files inside the project, a folder of
runs that is a link out of it included, show paths relative to it, and stop reading after two
minutes.

## What the ledger shows

- It attests Konstruct's own runs: those of `ask`, `crew` and `agent` that wrote a run record. A run
  made outside Konstruct, or one whose record was deleted before the build, leaves no trace in it.
- With `--receipts`, `verify` finds a record of the period in the folders given that is missing
  from the ledger. Without the records, it checks the ledger's own consistency and signature, not
  that the ledger holds every run.
- A run record carries digests and no signature. Whoever can write to `konstruct-out/runs/` can
  write a record that reads as a run, or delete one before the build. The ledger's signature attests
  what the signer gathered.
- The money at stake counts the traced numbers that read a result in a currency. A number the guard
  refused has no stake, as Konstruct did not compute it.
- A sample by value reaches only runs with money at stake; a uniform sample reaches every run.

## How it works

### The leaves and the tree

- Each run is one line of canonical JSON: its time of issue, kind, status, the digest of its
  record, its measures and its definitions.
- A leaf is the BLAKE2b digest of that line, in the domain of attest runs.
- Each node of the tree carries the totals of the measures and the money at stake beneath it, so the
  root commits to the period's totals as well as to every run.
- The tree has the shape of RFC 6962, as the proofs of metrics do.

### The id and the signature

- The id is the SHA-256 of the ledger's head: the period, the files found and left out, the totals,
  the rates, the drift, the number of leaves and the root.
- The signature is ed25519 over the id, with a domain of its own, so it cannot be taken for the
  signature of a proof, a pack or a receipt.
- The ledger and the sample are read back by writing them again and comparing the bytes, so a file in
  any other form is refused.

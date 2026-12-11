# Proof and trust

Konstruct reads lineage and formulas from code. The pages in this section check those claims against
real data, prove numbers to people outside the team, and let two organisations compare data without
sharing it. Read them in this order:

- [Check the lineage against the data](verify.md): run the project's SQL read-only to confirm each
  column edge, the ontology's keys and relationships, and the totals the SQL implies. The same command
  finds the rows behind a value, tests the dbt tests by planting bugs, runs conflicting definitions side
  by side, and measures what a change does to the numbers.
- [Answer receipts](receipts.md): record what an answer about the data rests on, and check later
  whether that basis still holds.
- [Prove a metric to an auditor](proofs.md): write a proof that a number was computed by its formula
  over a committed set of rows, which an auditor checks without the warehouse by sampling the rows.
- [Diligence packs](diligence.md): a signed pack of a company's KPIs, each proven and compared with a
  standard definition, that a lender, acquirer or board checks without the data.
- [Audit financial statements](assure.md): prove a company's statement lines, sample revenue, test the
  journal and reconcile cash and receivables, in a signed audit anyone checks without the data.
- [Private data handshake](handshake.md): learn how many customers two organisations share, and what
  they are worth, without either side's list leaving its machine.
- [Collateral pledge check](pledge.md): learn whether two lenders to one borrower hold the same
  vehicles, invoices or equipment, and how much each advanced against them, without either showing
  its collateral schedule.
- [Synthetic twins and simulated decisions](twin.md): make a synthetic copy of the raw data tuned to
  the project's numbers, and run a business decision through the project's models before it is made.

```{toctree}
:maxdepth: 1

verify
receipts
proofs
diligence
assure
handshake
pledge
twin
```

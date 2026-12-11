# Python API

Everything the command line and the MCP server do is available from Python, through one class,
{class}`konstruct.Project`, and typed results. Use it in scripts, notebooks and tests.

```python
import konstruct

project = konstruct.Project('path/to/repo')
project.build(update=True)

walk = project.impact('stg_payments.amount')
print(walk.summary())  # 8 columns, 4 relations, 5 tests, 1 exposure, 2 tasks and 2 business terms downstream.
for column in walk.columns:
    print(column.depth, column.label, column.transform, column.path)
```

## Results and errors

Every result is a dataclass, with three views of the same data:

| Call | What it gives |
|------|---------------|
| `str(result)` | The text the CLI prints to a pipe |
| `result.text(style)` | The same result drawn for a terminal. `style` is a `konstruct.interfaces.layout.Style`, which gives colour, Unicode and width |
| `result.to_dict()` | The JSON that `--json` and the MCP server return. `--json` and MCP add the result's `format_version` (see [Compatibility](outputs.md#compatibility)) |

Two errors cover most failures:

- A name that matches nothing, or several things, raises {class}`konstruct.QueryError`. Its
  `suggestions` are the closest names and its `hint` is a command to try.
- A `graph.json` written by a newer Konstruct raises {class}`konstruct.FormatError`.

## Packages

`konstruct.Project`, the result types it returns and {class}`konstruct.QueryError` are imported
from `konstruct` itself. The modules behind them are grouped by role, for code that needs one
directly:

| Package | Modules |
|---------|---------|
| `konstruct.core` | `graph` (the graph and its traversal), `sql` (column lineage from SQL), `mutate` (mutants of a query), `jsonio`, `yamlio` (YAML read by the core) |
| `konstruct.inputs` | `dbt`, `dbt_commit` (a dbt manifest as a commit's files are), `jinja`, `airflow`, `dagster`, `spark`, `looker`, `powerbi`, `loaders`, `ingestion`, `hcl`, `warehouse`, `usage` |
| `konstruct.engine` | `build`, `config`, `worker`, `snapshot` (a commit's files, and the user's private cache) |
| `konstruct.semantics` | `definitions`, `vocabulary`, `ontology`, `world`, `world_facts` (the world as facts to compare), `ossie`, `rows` (whether a composed formula counts its column's rows), `registry` |
| `konstruct.analysis` | `query`, `semantic`, `explain`, `english`, `conflicts`, `diff`, `gate`, `verify`, `integrity`, `mutation`, `why`, `conflict_data`, `seedfiles`, `measures`, `findings`, `release_notes`, `effect`, `timeline`, `review`, `seeds`, `synthesis`, `laws`, `history`, `receipts`, `lock`, `contract`, `sensitivity`, `erasure`, `answers` (queries checked and run for an answer), `guard` (the answer guard), `memory` (the crew's memory) |
| `konstruct.outputs` | `report`, `html`, `export`, `briefing` (the crew's briefing), `compiled` (the ontology as tables, relationships and metrics for the platform exports), `owl`, `semantic_view`, `metric_view`, `odcs` |
| `konstruct.interfaces` | `cli`, `project`, `mcp_server`, `skill`, `console`, `status`, `claude` (the conversation with Claude), `ask`, `agent`, `crew`, `crew_bus` (the crew's messages, budget and tool loop) |
| `konstruct.plugins` | `api` (the plugin API: protocols and types), `registry` (finding, enabling and loading plugins) |

### Read YAML as Konstruct does

`konstruct.core.yamlio` has `load(text, loader=None, *, lines=False)`, `load_all` and
`read(path, loader=None, *, lines=False)`. They read as PyYAML's safe loader reads, YAML 1.1.

- `loader` may be `yaml.SafeLoader`, `yaml.CSafeLoader` or None. Any other loader, a subclass of
  them included, raises `TypeError`.
- Text that cannot be read, or a source that is not `str` or `bytes`, raises a `yaml.YAMLError`.
- With `lines`, every mapping is a dict of string keys that holds its line as `__line__`.

## Open and build a project

A `Project` points at a repository and reads nothing until asked.
{meth}`~konstruct.Project.build` writes `konstruct-out/`. Every question reads the graph from there,
and reads it again whenever a build changes it.

```python
project = konstruct.Project('analytics')  # or any directory inside a built project
if not project.has_graph() or project.changed_inputs():
    result = project.build(update=True)  # reuse the analysis of anything unchanged
    print(result.inputs)  # {'dbt_projects': 1, 'warehouses': 1, ...}
    print(result.graph.warnings)  # problems with the inputs, if any
for finding in project.findings().findings:  # what `konstruct build` ends with
    print(finding.kind, finding.text, finding.command)
```

The repository's own warehouse connections and its paths outside the project are used, and dbt is
run, only once {meth}`~konstruct.Project.trust` has recorded them, as `konstruct trust` does (see
[Trusting a project's connections](configuration.md#trusting-a-projects-connections)).

```{eval-rst}
.. autoclass:: konstruct.Project
   :no-members:

.. automethod:: konstruct.Project.build
.. automethod:: konstruct.Project.has_graph
.. automethod:: konstruct.Project.changed_inputs
.. automethod:: konstruct.Project.config
.. automethod:: konstruct.Project.plugins
.. automethod:: konstruct.Project.trust
.. automethod:: konstruct.Project.findings
.. autoproperty:: konstruct.Project.graph
.. autoproperty:: konstruct.Project.root
.. autoproperty:: konstruct.Project.graph_path
.. autofunction:: konstruct.interfaces.project.find_out_dir
```

## Follow lineage: impact, trace and paths

```python
downstream = project.impact('orders.amount')
upstream = project.trace('customer_ltv.lifetime_value')
for column in upstream.columns:
    print(column.depth, column.label, column.transform, column.verified)

path = project.path_between('raw_payments', 'customer_dashboard')
print(' -> '.join(step.label for step in path.steps))
```

```{eval-rst}
.. automethod:: konstruct.Project.impact
.. automethod:: konstruct.Project.trace
.. automethod:: konstruct.Project.path_between
```

## Find and describe nodes

```python
project.search('lifetime value', kinds=['column']).results
project.search('revenue', mode='semantic').results  # by meaning: synonyms, formulas, lineage
project.describe('orders').columns
project.list(['model', 'table']).items
project.query('what breaks if stg_payments.amount changes').impact
```

```{eval-rst}
.. automethod:: konstruct.Project.search
.. automethod:: konstruct.Project.describe
.. automethod:: konstruct.Project.list
.. automethod:: konstruct.Project.query
```

## Formulas, definitions, conflicts and the ontology

```python
explanation = project.explain('orders.credit_card_amount')
print(explanation.composed)
# SUM(CASE WHEN raw_payments.payment_method = 'credit_card' THEN raw_payments.amount / 100 ELSE 0 END)
print(project.english('orders.credit_card_amount').english)
# the sum of ([amount] divided by 100 if [payment method] is 'credit_card', else 0)

term = project.define('lifetime value').terms[0]
print(term.definition, term.owner, [column.label for column in term.columns])

for conflict in project.conflicts().conflicts:
    print(conflict.idea, conflict.a.label, conflict.b.label, [d.detail for d in conflict.differences])

history = project.history('customers.customer_lifetime_value')
print([(change.commit.author, change.before, change.after) for change in history.formulas])
print(history.last_approval.commit.author if history.last_approval else None)

ontology = project.ontology()
print([(entity.name, entity.key) for entity in ontology.entities])
print(ontology.measure('customer lifetime value').columns[0].formula)
```

```{eval-rst}
.. automethod:: konstruct.Project.explain
.. automethod:: konstruct.Project.english
.. automethod:: konstruct.Project.history
.. automethod:: konstruct.Project.define
.. automethod:: konstruct.Project.brief
.. automethod:: konstruct.Project.conflicts
.. automethod:: konstruct.Project.ontology
.. automethod:: konstruct.Project.entity
.. automethod:: konstruct.Project.metric
.. automethod:: konstruct.Project.relate
.. automethod:: konstruct.Project.joins
.. automethod:: konstruct.Project.sensitivity
.. automethod:: konstruct.Project.erasure
.. automethod:: konstruct.Project.compile_metric
```

## Check SQL

```python
result = project.check_sql(open('query.sql').read())
if not result.passed:
    for finding in result.findings:
        print(finding.severity, finding.rule, finding.message, finding.fix)
    print(result.corrected)  # the SQL with the safe fixes applied, or None

history = project.check_history(days=30, pseudonymise=True)
for metric in history.shadow:
    print(metric.term, metric.detail, metric.queries, metric.users)
```

```{eval-rst}
.. automethod:: konstruct.Project.check_sql
.. automethod:: konstruct.Project.check_history
```

## Ask Claude, and make changes with Claude

- {meth}`~konstruct.Project.ask` answers a question with every number computed by Konstruct (see
  [`konstruct ask`: questions answered by Claude](../guide/ask.md)).
- {meth}`~konstruct.Project.agent` makes a change in a copy of the project and keeps it only when
  Konstruct verifies it (see [`konstruct agent`: changes made by Claude](../guide/agent.md)).
- Both need the `ai` extra and credentials for the Claude API, unless `client` is given. `client` is
  any object with a `send(request, timeout=None)` method that returns a
  `konstruct.interfaces.claude.Turn`, such as `konstruct.interfaces.claude.Replay`, which sends back
  recorded turns.
- {meth}`~konstruct.Project.verify_answer` needs no model.

```python
answer = project.ask('What was revenue in March?')
print(answer.text())  # the answer, then its receipt
answer.verified  # every number traced to a result Konstruct computed

change = project.agent('Count only settled payments in order amount', intend=['Order amount'])
if change.passed:
    print(change.description())
    change.apply()  # writes the files, uncommitted
```

```{eval-rst}
.. automethod:: konstruct.Project.ask
.. automethod:: konstruct.Project.agent
.. automethod:: konstruct.Project.verify_answer
```

## Run the crew

- {meth}`~konstruct.Project.crew_ask` runs the crew on a question (see [`konstruct crew`: a team of Claude agents](../guide/crew.md)).
- {meth}`~konstruct.Project.crew_watch` wakes it on what changed.
- {meth}`~konstruct.Project.crew_memory` reads its memory, and needs no model.
- `budget` is a `konstruct.interfaces.crew_bus.Budget`. The run is a
  `konstruct.interfaces.crew.CrewRun`, whose `to_dict()` is `crew.json`.
- As for `ask`, `client` may be any object with a `send(request)` method, such as
  `konstruct.interfaces.crew.replayed(path)`, which sends back the turns a crew.json recorded.

```python
from konstruct.interfaces.crew_bus import Budget

run = project.crew_ask('Why did revenue fall in March?', budget=Budget(requests=30, dollars=5))
print(run.text())  # the briefing, as Markdown
[(c.role, c.text) for c in run.briefing]  # each claim the Auditor passed, by the agent that made it
[(c.text, c.reasons) for c in run.struck]  # each claim it struck, and why
project.crew_memory(statuses=['stale'])['items']  # what went stale, with the change
```

```{eval-rst}
.. automethod:: konstruct.Project.crew_ask
.. automethod:: konstruct.Project.crew_watch
.. automethod:: konstruct.Project.crew_memory
```

## Attest agent runs

- {meth}`~konstruct.Project.attest_build` measures a period's runs of `ask`, `crew` and `agent` from
  their run records, and with `sign_key` signs and writes the ledger (see
  [`konstruct attest`: a signed ledger of agent runs](../guide/attest.md)).
- {meth}`~konstruct.Project.attest_verify` checks a ledger or a sample; its `trusted` is true when
  every check holds and the signer is the key pinned.
- {meth}`~konstruct.Project.attest_sample` draws runs from a ledger with a seed of 16 bytes or more
  that the relying party chooses after it receives the ledger.

```python
ledger = project.attest_build('2026-10-01', '2026-12-31', sign_key='ledger.key')
print(ledger.head['totals'], ledger.head['rates'])  # stated, traced, refused, passed and struck
checked = project.attest_verify(ledger.file, public_key=ledger.public_key, receipts=['konstruct-out/runs'])
print(checked.complete, [c['name'] for c in checked.checks if not c['ok']])
seed = 'audit committee, January 2027'
drawn = project.attest_sample(ledger.file, 25, seed=seed)  # by money at stake
print(project.attest_verify(drawn.file, public_key=ledger.public_key, seed=seed, ledger=ledger.file).trusted)
```

```{eval-rst}
.. automethod:: konstruct.Project.attest_build
.. automethod:: konstruct.Project.attest_verify
.. automethod:: konstruct.Project.attest_sample
```

## Check semantic layers

```python
result = project.conform(['semantic_views/'])
for finding in result.failing:
    print(finding['kind'], finding['name'], finding['verdict'], finding['detail'])
print(result.summary)  # metrics, conforms, differs, unbound, unparsed, and the counts of the rest
```

```{eval-rst}
.. automethod:: konstruct.Project.conform

.. autoclass:: konstruct.interfaces.project.Conformance
   :members: failing, to_dict
```

## Review changes

```python
change = project.diff(base='origin/main')
if change.breaking:
    for relation, column in change.breaking:
        print(f'{relation}.{column.column} is still read by {", ".join(column.breaks)}')
print(change.selection.command())  # dbt build --select <only what changed>

notes = project.release_notes('v1.4')
print(notes.markdown())
effects = project.effect('v1.4', models=['customers'])
print([(c.headline(), c.effect.summary()) for c in effects.changes if c.effect])

timeline = project.timeline('v1.4')  # how the business's meaning changed, commit by commit
print([(e.commit.by, [c.headline() for c in e.changes]) for e in timeline.entries])
print(project.timeline_effect('v1.4').release_notes())

review = project.review_effect('origin/main', seeds=True)  # the pull request comment, with its data effect
# each column proved unchanged or shown to change, on data Konstruct makes
review = project.review_effect('origin/main', synthesise=True)
print([(c.name, c.what(), c.departs) for c in review.changes])
print(review.markdown())
```

```{eval-rst}
.. automethod:: konstruct.Project.diff
.. automethod:: konstruct.Project.review
.. automethod:: konstruct.Project.review_effect
.. automethod:: konstruct.Project.gate
.. automethod:: konstruct.Project.release_notes
.. automethod:: konstruct.Project.effect
.. automethod:: konstruct.Project.timeline
.. automethod:: konstruct.Project.timeline_effect
```

## Check lineage against the data

```python
result = project.verify(seed=1729)
print(result.totals())  # {'claimed': 40, 'confirmed': 40, ...}

tests = project.mutate(models=['orders'], max_mutants=10)
print(tests.score)  # killed / (killed + survived)
for survivor in tests.models[0].survivors:
    print(survivor.mutant.description, survivor.suggestions[:1])

rows = project.why('customer_ltv.lifetime_value', {'customer_id': '3'})
print(rows.value, [c.values for c in rows.contributions])

for pair in project.verify_conflicts().pairs:  # each conflicting pair, run on the same rows
    print(pair.a, pair.b, pair.summary())

laws = project.laws(confirm=True)  # writes konstruct-out/laws.json, which the gate reads
for law in laws.laws:
    print(law.status, law.statement, law.detail)
```

```{eval-rst}
.. automethod:: konstruct.Project.verify
.. automethod:: konstruct.Project.mutate
.. automethod:: konstruct.Project.why
.. automethod:: konstruct.Project.verify_conflicts
.. automethod:: konstruct.Project.laws
```

## Record receipts, prove metrics and pack KPIs

```python
receipt = project.receipt(['customer_ltv.lifetime_value'], question='LTV of customer 3?')
print(receipt.citation)
print([(r.id, r.status) for r in project.check_receipts().receipts])

proof = project.prove('revenue.total_revenue', as_of='2026-09-30')  # .kproof and .kdata
verdict = project.audit(proof.path, code=True)
print(verdict.passed, [c['status'] for c in verdict.checks])

packed = project.diligence_pack(as_of='2026-09-30', sign_key='company.key')  # the KPI pack
checked = project.diligence_verify(packed.directory, public_key=packed.public_key)  # the counterparty
print(checked.headline, [(k['key'], k['verdict']) for k in checked.kpis])

audit = project.assure_run(period='FY2026', materiality=100_000, sign_key='audit.key')  # the audit
print(audit.opinion['line'], project.assure_verify(audit.directory, public_key=audit.public_key).complete)

from konstruct.analysis.pledge import Schedule

book = Schedule('book.csv', ['vin'], advanced='advanced', kind='vehicle')  # a collateral schedule
print(project.pledge_check(book).refused_total)
project.pledge_offer(book, 'offer.kp', sign_key='lender.key', borrower='Borrower B-1')  # send offer.kp
result = project.pledge_finish('answer.kp', receipt='receipt.kp', sign_key='lender.key')
print(result.count, result.by_kind, project.pledge_verify('receipt.kp').ok)
```

```{eval-rst}
.. automethod:: konstruct.Project.receipt
.. automethod:: konstruct.Project.receipts
.. automethod:: konstruct.Project.check_receipts
.. automethod:: konstruct.Project.prove
.. automethod:: konstruct.Project.audit
.. automethod:: konstruct.Project.open_proof
.. automethod:: konstruct.Project.assure_run
.. automethod:: konstruct.Project.assure_confirm
.. automethod:: konstruct.Project.assure_verify
.. automethod:: konstruct.Project.diligence_pack
.. automethod:: konstruct.Project.diligence_open
.. automethod:: konstruct.Project.diligence_verify
.. automethod:: konstruct.Project.pledge_check
.. automethod:: konstruct.Project.pledge_offer
.. automethod:: konstruct.Project.pledge_answer
.. automethod:: konstruct.Project.pledge_finish
.. automethod:: konstruct.Project.pledge_verify
```

## Pin what you read, and check contracts

```python
project.lock()  # pin the upstream columns this project reads in konstruct.lock
pins = project.check_lock()
for pinned in pins.changes:
    print(pinned.column, pinned.reasons, pinned.accept)

contracts = project.export('odcs')  # ODCS 3.2 data contracts, one YAML document per model
checked = project.check_contract(Path('contracts/orders.yml'))
for finding in checked.findings:
    print(finding.severity, finding.kind, finding.where, finding.message)
```

```{eval-rst}
.. automethod:: konstruct.Project.lock
.. automethod:: konstruct.Project.check_lock
.. automethod:: konstruct.Project.export
.. automethod:: konstruct.Project.check_contract
```

## Result types

### Walks and items

```{eval-rst}
.. autoclass:: konstruct.Walk
   :members:
   :exclude-members: SECTIONS

.. autoclass:: konstruct.Item
   :members:

.. autoclass:: konstruct.PathResult
   :members:

.. autoclass:: konstruct.SearchResult
   :members:

.. autoclass:: konstruct.Listing
   :members:

.. autoclass:: konstruct.Description
   :members:
   :exclude-members: LISTS, HIDDEN_ATTRS

.. autoclass:: konstruct.QueryResult
   :members:
   :exclude-members: EDGE_LIMIT

.. autoclass:: konstruct.EdgeItem
   :members:
```

### Formulas

```{eval-rst}
.. autoclass:: konstruct.Explanation
   :members:

.. autoclass:: konstruct.analysis.explain.Step
   :members:

.. autoclass:: konstruct.analysis.english.English
   :members:

.. autoclass:: konstruct.analysis.english.Rows
   :members:

.. autoclass:: konstruct.analysis.english.Term
   :members:

.. autoclass:: konstruct.analysis.english.Name
   :members:
```

### History

```{eval-rst}
.. autoclass:: konstruct.analysis.history.History
   :members:

.. autoclass:: konstruct.analysis.history.FormulaChange
   :members:

.. autoclass:: konstruct.analysis.history.TermChange
   :members:

.. autoclass:: konstruct.analysis.history.Commit
   :members:
```

### Business terms

```{eval-rst}
.. autoclass:: konstruct.Definitions
   :members:

.. autoclass:: konstruct.TermDefinition
   :members:
```

### Ontology

```{eval-rst}
.. autoclass:: konstruct.semantics.ontology.Ontology
   :members:

.. autoclass:: konstruct.semantics.ontology.Entity
   :members:

.. autoclass:: konstruct.semantics.ontology.Measure
   :members:

.. autoclass:: konstruct.semantics.ontology.MeasureColumn
   :members:

.. autoclass:: konstruct.semantics.ontology.Relationship
   :members:

.. autoclass:: konstruct.semantics.world.EntityDetail
   :members:

.. autoclass:: konstruct.semantics.world.Property
   :members:

.. autoclass:: konstruct.semantics.world.Metrics
   :members:

.. autoclass:: konstruct.semantics.world.Metric
   :members:

.. autoclass:: konstruct.analysis.question.Brief
   :members:

.. autoclass:: konstruct.analysis.question.BriefTerm
   :members:

.. autoclass:: konstruct.analysis.question.BriefTable
   :members:

.. autoclass:: konstruct.analysis.question.BriefColumn
   :members:

.. autoclass:: konstruct.analysis.question.BriefJoin
   :members:

.. autoclass:: konstruct.semantics.world.Connection
   :members:

.. autoclass:: konstruct.semantics.world.Hop
   :members:

.. autoclass:: konstruct.analysis.joins.Joins
   :members:

.. autoclass:: konstruct.analysis.joins.ProposedJoin
   :members:

.. autoclass:: konstruct.analysis.joins.JoinColumn
   :members:

.. autoclass:: konstruct.analysis.joins.Contradicted
   :members:

.. autoclass:: konstruct.analysis.compile.Compiled
   :members:

.. autoclass:: konstruct.analysis.compile.OntologyQuery
   :members:

.. autoclass:: konstruct.analysis.compile.Fact
   :members:

.. autoclass:: konstruct.analysis.compile.RequiredFilter
   :members:

.. autoclass:: konstruct.analysis.compile.Refusal
   :members:

.. autoclass:: konstruct.semantics.ontology.Rule
   :members:
```

### Sensitive data

```{eval-rst}
.. autoclass:: konstruct.analysis.sensitivity.Sensitivity
   :members:

.. autoclass:: konstruct.analysis.sensitivity.SensitiveColumn
   :members:

.. autoclass:: konstruct.analysis.sensitivity.Mark
   :members:

.. autoclass:: konstruct.analysis.sensitivity.Sanitised
   :members:

.. autoclass:: konstruct.analysis.sensitivity.ExposureFlow
   :members:

.. autoclass:: konstruct.analysis.sensitivity.Reference
   :members:

.. autoclass:: konstruct.analysis.sensitivity.UnmaskedCopy
   :members:

.. autoclass:: konstruct.analysis.sensitivity.Uncertain
   :members:

.. autoclass:: konstruct.analysis.sensitivity.Settings
   :members:

.. autoclass:: konstruct.analysis.erasure.ErasureMap
   :members:

.. autoclass:: konstruct.analysis.erasure.Holding
   :members:

.. autoclass:: konstruct.analysis.erasure.ErasureKey
   :members:
```

### Conflicts

```{eval-rst}
.. autoclass:: konstruct.analysis.conflicts.Conflicts
   :members:

.. autoclass:: konstruct.analysis.conflicts.Conflict
   :members:

.. autoclass:: konstruct.analysis.conflicts.Side
   :members:

.. autoclass:: konstruct.analysis.conflicts.Difference
   :members:
```

### Conflicts on the data

```{eval-rst}
.. autoclass:: konstruct.analysis.conflict_data.ConflictsOnData
   :members:

.. autoclass:: konstruct.analysis.conflict_data.PairOnData
   :members:

.. autoclass:: konstruct.analysis.conflict_data.ExampleRow
   :members:
```

{mod}`konstruct.analysis.seedfiles` reads a dbt seed from its file. It checks the path, opens the
file without following a link, and hands DuckDB a private copy, never the project's path:

```python
from konstruct.analysis.seedfiles import load_seeds, read_seed, seed_files

seeds = seed_files(project.graph, project.root)  # {relation: SeedFile}, only files inside the project
tables, skipped = load_seeds(con, project.root, seeds)  # into a DuckDB connection not yet locked
```

```{eval-rst}
.. automodule:: konstruct.analysis.seedfiles
   :members: seed_files, read_seed, load_seeds, SeedFile
```

### Changes

```{eval-rst}
.. autoclass:: konstruct.analysis.diff.Diff
   :members:

.. autoclass:: konstruct.analysis.review.Review
   :members:

.. autoclass:: konstruct.analysis.review.MeaningChange
   :members:

.. autoclass:: konstruct.analysis.review.Definition
   :members:

.. autoclass:: konstruct.analysis.review.Reader
   :members:

.. autoclass:: konstruct.analysis.diff.RelationChange
   :members:

.. autoclass:: konstruct.analysis.diff.ColumnChange
   :members:

.. autoclass:: konstruct.analysis.diff.DagChange
   :members:

.. autoclass:: konstruct.analysis.diff.YamlChange
   :members:

.. autoclass:: konstruct.analysis.diff.DefinitionsChange
   :members:

.. autoclass:: konstruct.analysis.diff.Selection
   :members:
```

### The gate

```{eval-rst}
.. autoclass:: konstruct.analysis.gate.Gate
   :members:

.. autoclass:: konstruct.analysis.gate.Finding
   :members:
```

### SQL checks

```{eval-rst}
.. autoclass:: konstruct.analysis.checksql.SqlCheck
   :members:

.. autoclass:: konstruct.analysis.checksql.Finding
   :members:

.. autoclass:: konstruct.analysis.checksql.HistoryCheck
   :members:

.. autoclass:: konstruct.analysis.checksql.ShadowMetric
   :members:

.. autoclass:: konstruct.analysis.checksql.Adoption
   :members:
```

### Verification

```{eval-rst}
.. autoclass:: konstruct.analysis.verify.Verification
   :members:

.. autoclass:: konstruct.analysis.verify.ModelResult
   :members:

.. autoclass:: konstruct.analysis.integrity.KeyCheck
   :members:

.. autoclass:: konstruct.analysis.integrity.LinkCheck
   :members:
```

### Mutation testing

```{eval-rst}
.. autoclass:: konstruct.analysis.mutation.MutationTesting
   :members:

.. autoclass:: konstruct.analysis.mutation.ModelMutation
   :members:

.. autoclass:: konstruct.analysis.mutation.MutantResult
   :members:

.. autoclass:: konstruct.analysis.mutation.TestCheck
   :members:

.. autoclass:: konstruct.analysis.mutation.Suggestion
   :members:

.. autoclass:: konstruct.analysis.mutation.ColumnScore
   :members:

.. autoclass:: konstruct.core.mutate.Mutant
   :members:

.. autofunction:: konstruct.core.mutate.mutants
```

### The rows behind a value

```{eval-rst}
.. autoclass:: konstruct.analysis.why.Why
   :members:

.. autoclass:: konstruct.analysis.why.Contribution
   :members:

.. autoclass:: konstruct.analysis.why.Exclusion
   :members:

.. autoclass:: konstruct.analysis.why.SourceRow
   :members:

.. autoclass:: konstruct.analysis.why.Aggregate
   :members:
```

### Data laws

```{eval-rst}
.. autofunction:: konstruct.analysis.laws.propose

.. autofunction:: konstruct.analysis.laws.confirm

.. autofunction:: konstruct.analysis.laws.violations

.. autofunction:: konstruct.analysis.laws.load

.. autofunction:: konstruct.analysis.laws.recorded

.. autoclass:: konstruct.analysis.laws.Laws
   :members:

.. autoclass:: konstruct.analysis.laws.Law
   :members:

.. autoclass:: konstruct.analysis.laws.Term
   :members:

.. autoclass:: konstruct.analysis.laws.Step
   :members:

.. autoclass:: konstruct.analysis.laws.Violation
   :members:

.. autoclass:: konstruct.analysis.laws.Failure
   :members:

.. autoclass:: konstruct.analysis.laws.Blocked
   :members:
```

### Answer receipts

```{eval-rst}
.. autoclass:: konstruct.analysis.receipts.Receipt
   :members:

.. autoclass:: konstruct.analysis.receipts.Build
   :members:

.. autoclass:: konstruct.analysis.receipts.ReceiptCheck
   :members:

.. autoclass:: konstruct.analysis.receipts.CheckedReceipt
   :members:
```

### Verifiable metrics

```{eval-rst}
.. autoclass:: konstruct.analysis.proofs.Proved
   :members:

.. autoclass:: konstruct.analysis.proofs.Audited
   :members:

.. autoclass:: konstruct.analysis.proofs.CodeCheck
   :members:

.. autoclass:: konstruct.analysis.proofs.Opened
   :members:
```

### Assurance

```{eval-rst}
.. autoclass:: konstruct.analysis.assure.Assured
   :members:

.. autoclass:: konstruct.analysis.assure.Verified
   :members:

.. autoclass:: konstruct.analysis.assure.Confirmation
   :members:
```

### Diligence packs

```{eval-rst}
.. autoclass:: konstruct.analysis.diligence.Packed
   :members:

.. autoclass:: konstruct.analysis.diligence.Verified
   :members:

.. autoclass:: konstruct.analysis.diligence.Matched
   :members:
```

### Collateral pledge checks

```{eval-rst}
.. autoclass:: konstruct.analysis.pledge.Schedule
   :members:

.. autoclass:: konstruct.analysis.pledge.ScheduleCheck
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeOffer
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeAnswer
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeResult
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeVerification
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeRound
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeSummary
   :members:

.. autoclass:: konstruct.analysis.pledge.PledgeError
```

### Attest ledgers

```{eval-rst}
.. autoclass:: konstruct.analysis.attest.AttestLedger
   :members:

.. autoclass:: konstruct.analysis.attest.AttestVerification
   :members:

.. autoclass:: konstruct.analysis.attest.AttestSample
   :members:

.. autoclass:: konstruct.analysis.attest.AttestError
```

### The lineage lockfile

```{eval-rst}
.. autofunction:: konstruct.analysis.lock.lock

.. autofunction:: konstruct.analysis.lock.check

.. autofunction:: konstruct.analysis.lock.check_consumers

.. autoclass:: konstruct.analysis.lock.LockResult
   :members:

.. autoclass:: konstruct.analysis.lock.LockCheck
   :members:

.. autoclass:: konstruct.analysis.lock.PinChange
   :members:

.. autoclass:: konstruct.analysis.lock.Attribution
   :members:

.. autoclass:: konstruct.analysis.lock.Lockfile
   :members:

.. autoclass:: konstruct.analysis.lock.Pin
   :members:

.. autoclass:: konstruct.analysis.lock.Rows
   :members:

.. autoclass:: konstruct.analysis.lock.PinnedTerm
   :members:

.. autoclass:: konstruct.analysis.lock.LockError
```

### Data contracts

```{eval-rst}
.. autofunction:: konstruct.analysis.contract.check_contract

.. autoclass:: konstruct.analysis.contract.ContractCheck
   :members:

.. autoclass:: konstruct.analysis.contract.Finding
   :members:

.. autofunction:: konstruct.outputs.odcs.export
```

### Builds

```{eval-rst}
.. autoclass:: konstruct.engine.build.BuildResult
   :members:

.. autoclass:: konstruct.analysis.findings.TopFindings
   :members:

.. autoclass:: konstruct.analysis.findings.Finding
   :members:
```

## The graph

`project.graph` is the {class}`konstruct.Graph` behind every answer. Use it for anything the
questions above do not cover.

- Nodes and edges are dataclasses: `dataclasses.fields`, `asdict` and `replace` work on them.
- `vars(node)` is empty, as their fields are not in a `__dict__`.
- The edge kinds and their directions are listed in [Outputs and the graph format](outputs.md).

```python
graph = project.graph
orders = graph.resolve('orders')[0]
for column in graph.columns_of(orders.id):
    upstream = [graph.label(graph.nodes[e.target]) for e in graph.out_edges(column.id, 'derived_from')]
    print(column.name, column.attrs.get('expression'), upstream)
```

```{eval-rst}
.. autoclass:: konstruct.Graph
   :members: read, from_json, from_dict, write, to_dict, resolve, label, node_for_relation, nodes_for_relation, columns_of, column, parent_of, out_edges, in_edges, impact, trace, path, add_node, add_edge, warn

.. autoclass:: konstruct.Node
   :members:

.. autoclass:: konstruct.Edge
   :members:

.. autoclass:: konstruct.core.graph.Step
   :members:
```

## Lower-level modules

These modules are stable enough to build on. `Project` is the supported entry point.

### SQL lineage

```{eval-rst}
.. autofunction:: konstruct.core.sql.analyse

.. autoclass:: konstruct.core.sql.StatementLineage
   :members:

.. autoclass:: konstruct.core.sql.ColumnSource
   :members:
```

### Release notes

```{eval-rst}
.. autoclass:: konstruct.analysis.release_notes.ReleaseNotes
   :members:

.. autoclass:: konstruct.analysis.release_notes.Change
   :members:

.. autoclass:: konstruct.analysis.release_notes.Affected
   :members:

.. autoclass:: konstruct.analysis.release_notes.Approval
   :members:

.. autoclass:: konstruct.analysis.effect.Effect
   :members:

.. autoclass:: konstruct.analysis.effect.ColumnEffect
   :members:
```

### Timeline

```{eval-rst}
.. autoclass:: konstruct.analysis.timeline.Timeline
   :members:

.. autoclass:: konstruct.analysis.timeline.Entry
   :members:

.. autoclass:: konstruct.semantics.world_facts.WorldChange
   :members:

.. autoclass:: konstruct.semantics.world_facts.World
   :members:

.. autofunction:: konstruct.semantics.world_facts.world_diff
```

### Search by meaning

```{eval-rst}
.. autofunction:: konstruct.analysis.semantic.search

.. autofunction:: konstruct.analysis.semantic.similar

.. autoclass:: konstruct.analysis.semantic.SimilarResult
   :members:

.. autofunction:: konstruct.analysis.semantic.vector_index
```

### Formulas, conflicts and export

```{eval-rst}
.. autoclass:: konstruct.analysis.explain.Explainer
   :members: explain, compose, steps, summaries

.. autofunction:: konstruct.analysis.explain.explain

.. autofunction:: konstruct.analysis.conflicts.find_conflicts

.. autofunction:: konstruct.analysis.conflicts.core

.. autofunction:: konstruct.outputs.export.export
```

### Business definitions

```{eval-rst}
.. autofunction:: konstruct.semantics.definitions.parse

.. autofunction:: konstruct.semantics.definitions.parse_file

.. autofunction:: konstruct.semantics.definitions.validate

.. autoclass:: konstruct.semantics.definitions.Term
   :members: name, definition, synonyms, owner, status, approved, grain, columns, filters, unit, currency, related, exceptions, slug, names

.. autoclass:: konstruct.semantics.definitions.Owner
```

### Configuration, usage and builds

```{eval-rst}
.. autofunction:: konstruct.engine.config.load_config

.. autoclass:: konstruct.engine.trust.Trust
   :members:

.. autofunction:: konstruct.engine.trust.check

.. autofunction:: konstruct.engine.trust.trust

.. autofunction:: konstruct.engine.trust.revoke

.. autofunction:: konstruct.engine.trust.trust_file

.. autoclass:: konstruct.inputs.usage.UsageSettings
   :members:

.. autofunction:: konstruct.engine.build.build
```

## Plugins

The plugin API: what a plugin provides for each entry-point group, and what Konstruct gives it
(see [Writing a Konstruct plugin](../guide/plugins.md)). Everything here is imported from
`konstruct.plugins`.

```{eval-rst}
.. autodata:: konstruct.plugins.api.API_VERSION

.. autodata:: konstruct.plugins.api.RESERVED_NODE_ATTRS
   :no-value:

.. autodata:: konstruct.plugins.api.PLUGIN_NODE_ATTRS

.. autodata:: konstruct.plugins.api.PLUGIN_LIST_ATTRS

.. autodata:: konstruct.plugins.api.PLUGIN_MAP_ATTRS

.. autodata:: konstruct.plugins.api.RESERVED_EDGE_ATTRS
   :no-value:

.. autodata:: konstruct.plugins.api.MAX_DEPTH

.. autoclass:: konstruct.plugins.InputPlugin
   :members:

.. autoclass:: konstruct.plugins.InputFile
   :members:

.. autoclass:: konstruct.plugins.InputContext
   :members:

.. autoclass:: konstruct.plugins.Fragment
   :members:

.. autoclass:: konstruct.plugins.PluginNode
   :members:

.. autoclass:: konstruct.plugins.PluginEdge
   :members:

.. autoclass:: konstruct.plugins.Relation
   :members:

.. autoclass:: konstruct.plugins.Column
   :members:

.. autoclass:: konstruct.plugins.Sql
   :members:

.. autoclass:: konstruct.plugins.Source
   :members:

.. autoclass:: konstruct.plugins.ExportPlugin
   :members:

.. autoclass:: konstruct.plugins.ExportRequest
   :members:

.. autoclass:: konstruct.plugins.CheckPlugin
   :members:

.. autoclass:: konstruct.plugins.CheckContext
   :members:

.. autoclass:: konstruct.plugins.ToolsPlugin
   :members:

.. autoclass:: konstruct.plugins.Plugins
   :members: plugins, missing, off, problems, discover, for_config, builtin, get, group, installed, names, tools

.. autoclass:: konstruct.plugins.Plugin
   :members:

.. autoexception:: konstruct.plugins.PluginError
```

## Errors

```{eval-rst}
.. autoexception:: konstruct.QueryError

.. autoexception:: konstruct.FormatError

.. autoexception:: konstruct.analysis.diff.DiffError

.. autoexception:: konstruct.engine.config.ConfigError

.. autoexception:: konstruct.engine.config.UntrustedConfig

.. autoexception:: konstruct.inputs.warehouse.MissingDriver
```

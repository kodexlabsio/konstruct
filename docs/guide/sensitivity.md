# Sensitive data and erasure

Konstruct follows sensitive data, such as personal data, through the column lineage: from the
columns marked sensitive to every column, model and exposure computed from them, stopping only where
a transform removes the sensitivity. Use it to see where such data ends up, to stop a change from
moving it somewhere new, and to find every copy of one person's data.

| Command | Use it to |
|---------|-----------|
| `konstruct sensitivity` | See where sensitive data goes, and which models and exposures receive it without being marked to |
| `konstruct gate` | Fail a change that moves sensitive data into a model or exposure not marked to hold it |
| `konstruct erasure <key>` | List every relation that holds one person's rows, and what each needs to erase them |

## Mark sensitive columns

Konstruct reuses the classification a project already has. A column is marked sensitive by any of
these.

**A business term** with a `sensitivity` in `definitions.yml`. Each column the term binds is marked,
and a relation the term binds is marked to hold such data. The value is a word for the kind of data,
such as `personal`:

```yaml
- name: Customer name
  definition: A customer's first and last name, which identify a person.
  sensitivity: personal
  columns: [raw_customers.first_name, raw_customers.last_name]
```

**An ontology pack.** A pack's term can carry a `sensitivity` too, and marks the columns it binds in
the schema it matches, as the pack's other terms do (see [Ontology packs](ontology-packs.md)).

**The warehouse.** A tag that classifies data marks the column it is on, and every column of the
table it is on. These tags count:

- `PII`, `PHI`, `PCI`, `SENSITIVE`, `CONFIDENTIAL`, `GDPR` and `PERSONAL_DATA`;
- Snowflake's `PRIVACY_CATEGORY` and `SEMANTIC_CATEGORY`;
- a `SENSITIVITY` or `CLASSIFICATION` tag, whose value names the kind of data;
- Databricks' `class.*` tags;
- any tag that `[sensitivity] tags` names.

A tag whose value is `none`, `public` or `insensitive` marks nothing. A masking policy marks its
column too.

What Konstruct reads from each warehouse:

- **Snowflake**: object tags and masking policies, from the account usage views. These need the
  SNOWFLAKE database's imported privileges, and lag the account by up to two hours. A tag a column
  inherits from its schema or database is not read.
- **Databricks**: column tags and column masks.
- **BigQuery**: policy tags.

Governance a role cannot read is a build warning, and marks no column.

## See where sensitive data goes

```text
$ konstruct sensitivity
Sensitive data in the graph
7 sensitive columns in 4 relations (2 marked, 5 through lineage); 5 in built relations not marked to hold the data; 1 exposure showing it, 1 not marked to.

Columns (7)
  customer_ltv.first_name   personal  direct from raw_customers.first_name  not marked to hold it
  customers.first_name      personal  direct from raw_customers.first_name  not marked to hold it
  ...
```

For each sensitive column, the report gives what marks it (or the marked columns it comes from),
whether its model is marked to hold it, and the exposures that show it. It also lists the reads that
a sanitiser or a large enough aggregate stops, the columns that only join or filter, tables that copy
a masked column in clear, and relations whose lineage is not known.

| Usage | Effect |
|-------|--------|
| `konstruct sensitivity` | Report on the whole graph |
| `konstruct sensitivity <table or column>` | Report on one table or column. For a column, it shows the path from the marked column and the reads of it a sanitiser stops |
| `--strict` | Exit with status 1 when sensitive data reaches a built model or exposure not marked to hold it, or a table copies a masked column in clear |

## How sensitivity flows

### What carries it

A column computed from a sensitive column is sensitive too, with the same kind of data, whether it
copies the value or transforms it. That includes:

- a rename, `UPPER`, `CONCAT` or `LEFT`;
- a `CASE` branch or condition, and `COALESCE`;
- either side of a `UNION`;
- a window function, a CTE, a join that brings the column in, or a count.

Every field of a sensitive struct or map is sensitive (`profile.email`, `profile['email']`), and so
is a struct with a sensitive field.

### Hashes keep it

`MD5`, `SHA1`, `SHA2`, `SHA256`, `HASH`, `FARM_FINGERPRINT`, `STANDARD_HASH`, `XXHASH64` and the
like can be undone by hashing a guess, which finds a PIN, the first letters of an address or a known
email address at once. So a column whose every read is hashed stays sensitive, and is shown as
`pseudonymised`.

### What stops it

Sensitivity stops only where every read of the column in the expression is inside one of these:

| Transform | When |
|-----------|------|
| A function `[sensitivity] sanitisers` names | Always: a tokenisation or masking function you trust |
| `SUM`, `AVG`, `COUNT`, `STDDEV`, `VARIANCE` and their kin | When the SQL requires every group to hold at least *k* distinct values of a key (`[sensitivity] k`, 10 by default): `HAVING COUNT(DISTINCT customer_id) >= 10` |

An aggregate only stops sensitivity when the key it counts identifies people:

- A count of rows proves nothing, since one person can have any number of rows. So
  `HAVING COUNT(*) >= 10` keeps the column sensitive.
- A count of the input's own row or primary key (`COUNT(DISTINCT payment_id)` over payments) proves
  nothing either, since it is unique per row.
- The key counted must be a foreign key to the key of an entity whose own relation has a column
  marked sensitive, such as users with a name (orders would not do). A dbt `relationships` test, an
  ontology pack's or an Ossie model's relationship, or a join to the entity's key shows this.
- In the gate, a test, a join or an entity term in a file the change touches is not taken as such
  evidence, so a change cannot make its own key count people.

The statement must also leave no room for a group, or a difference of two aggregates, that is one
person's value:

- It reads one relation, with no join (a comma between tables is a join) and no `WHERE`.
- It has at most one `GROUP BY`, on no identifier, unique or sensitive column, and with no `ROLLUP`,
  `CUBE` or `GROUPING SETS`.
- Its `HAVING` is that count and nothing else.
- The aggregate is the expression's only one, is not a window function, has no `FILTER`, and reads
  the sensitive column alone, with no `CASE`, `IF` or comparison inside it.

### What keeps it

Anything else keeps the column sensitive, including:

- `MIN`, `MAX`, `MEDIAN`, `ANY_VALUE`, `ARRAY_AGG` and `STRING_AGG`, which return or collect
  individual values;
- a conditional count (`COUNT(CASE ...)`, `COUNT_IF`);
- `md5(email) || email`;
- an expression Konstruct cannot read.

Two cases are reported separately:

- A column that only joins, filters or groups a relation's rows does not pass its values on. It is
  listed, and the relation's columns stay as they are.
- A relation fed by one with sensitive columns through SQL whose columns Konstruct does not know (a
  `SELECT *` over a table of unknown columns, say) is listed as one that may hold the data.

## Mark what may hold it

A built relation or an exposure that receives sensitive data should be marked to hold it, in one of
three ways:

- listed in `[sensitivity] holders` in `konstruct.toml`;
- bound to a sensitive term in `definitions.yml`;
- for one column, marked itself.

```toml
[sensitivity]
holders = ["stg_customers", "customers", "crm_*"]
sanitisers = ["tokenise"]
tags = ["restricted"]
k = 10
```

| Setting | Meaning |
|---------|---------|
| `holders` | Relations and exposures marked to hold sensitive data, by name, label, warehouse name or id. Each entry is a glob pattern |
| `sanitisers` | Functions that remove sensitivity, such as your tokenisation or masking function |
| `tags` | More warehouse tags that mark a column sensitive |
| `k` | How many distinct keys each group of an aggregate must hold for the aggregate to stop sensitivity (default 10) |

## The gate

`konstruct gate`, and the GitHub Action with `gate: true`, fail a change that moves sensitive data
where it is not marked to go (see [Check a change before you propose it](reviewing-changes.md#check-a-change-before-you-propose-it)).
Three rules cover sensitive data.

| Rule | Fails when |
|------|------------|
| `sensitive-flow` | A column or exposure the change adds or alters receives sensitive data, and its model or exposure is not marked to hold it |
| `unmasked-copy` | A table or materialised view the change alters copies a column the warehouse masks, unsanitised, with no masking policy of its own |
| `sensitivity-removed` | The change takes a sensitivity mark away |

### `sensitive-flow`

- A column the change adds or alters, or an exposure it adds or one that reads such a column,
  receives sensitive data, and its model or exposure is not marked to hold it.
- Or a relation the change alters, or one a SQL file it changes builds, reads sensitive data through
  SQL whose columns Konstruct does not know, such as a statement whose column lineage fails.
- The data counts as sensitive when the relation it reads holds it at the base, even if it no longer
  does after the change.

### `unmasked-copy`

A view is not a copy: the warehouse masks what it reads as it reads it. Only a table or materialised
view fails this rule.

### `sensitivity-removed`

The change fails this rule when it:

- removes a sensitive term from `definitions.yml`, removes or changes its `sensitivity`, or takes a
  column out of it;
- turns off, in `[ontologies] packs`, an ontology pack whose terms mark columns sensitive;
- leaves a column that a sensitive term binds at the base unbound, as when the model that creates it
  no longer has column lineage.

### What the gate judges

Only what the change alters is judged, so data that already flows does not fail the gate. Nothing in
the change can mark what it alters to hold the data:

- The settings are the strictest of the base's and the working tree's: a holder or a sanitiser counts
  only when the base has it too.
- A base whose settings cannot be read (it has no configuration, an invalid one, or is a commit a
  shallow clone lacks) counts as one with none.
- A column the change adds or alters is not held because of a mark on it, whether from
  `definitions.yml`, an ontology pack or the warehouse.
- A term the change adds or rebinds marks no relation to hold the data.

So the gate fails such a change until its holder is marked on the base, in a change of its own,
reviewed by the data's owner.

A build from files alone, as the gate from the MCP server and the coding agent hook make, keeps the
tags the last build read from the warehouse, and the masking policies on tables nothing in the
project builds. Rebuilding a table drops a policy set on its column, so a built table's policy is
read from the warehouse again before it counts.

### When the gate builds the base

When a term binds nothing, or a relation the change touches reads another with no column lineage,
the gate also builds the base from the files of its commit (whatever `.gitattributes` says) to
compare the marks there with those after the change.

- The base is read in the dialect that `--dialect` gave the head's build, and each project without a
  profile is read for the adapter the head's build took from the repository's files (see
  [The SQL dialect](inputs-dialect.md#read-from-the-repositorys-files)).
- If the base cannot be built, each of these cases counts as a finding, and so does a term the change
  leaves alone that the base does not have.

The gate keeps that graph for the next gate on the same commit, in the user's cache directory:
`$XDG_CACHE_HOME/konstruct/base`, otherwise `~/.cache/konstruct/base`,
`~/Library/Caches/konstruct/base` or `%LOCALAPPDATA%\konstruct\base`.

- Nothing in the repository, and no setting in its configuration, decides where the gate reads that
  graph from.
- It reads it only from a file and a directory that are the user's own, are not links, and that no
  one else can write.
- The key covers the repository, the commit, the project's directory, the versions of Konstruct,
  sqlglot and every installed plugin, and the dialect and adapters above.
- In CI (`CI` or `GITHUB_ACTIONS` set) the gate keeps no graph. A fresh runner gains nothing from
  one, and a restored cache could hold one a pull request wrote.

For the same reason, run the gate in CI before any step that runs the pull request's own code, such
as its tests or its build scripts, so that nothing the change contains has run on the runner when the
gate reads it.

## Find one person's data

`konstruct erasure <key>` answers where one person's data ends up. The key is a column
(`customers.customer_id`), an entity of the [ontology](ontology.md) (`customer`), or a table, for the
key of the entity it holds.

```text
$ konstruct erasure customer
Erasure map for customers.customer_id (customer)
10 relations hold the rows of a customer (3 delete, 3 none, 4 rebuild); 1 exposure shows it.

  relation        action   key                                        personal data
  customer_ltv    rebuild  customer_id (copy)                         first_name
  customers       rebuild  customer_id (key)                          first_name, last_name
  finance_orders  rebuild  customer_id (copy); order_id (key)
  orders          rebuild  customer_id (foreign key); order_id (key)
  raw_customers   delete   id (copy)                                  first_name, last_name
  ...
```

### What it follows

Konstruct follows the key:

- up and down the column lineage, through copies, transformed copies (a cast or a trim) and hashed
  copies. A count of keys holds none;
- across every key column of its entity;
- through the foreign keys that refer to it, and the columns a join matches to it: a dbt
  `relationships` test, a join, or an ontology pack's or an Ossie model's relationship;
- to the person's personal data copied on without the key, such as a list of email addresses;
- to the rows the person owns. The key of a relation whose rows refer to the person (an order's
  `order_id`) is followed in turn, for `--levels` steps (3 by default), so the payments of the
  person's orders are found too.

### The action for each relation

| Action | For |
|--------|-----|
| `delete` | A source, a seed or a table nothing in the graph builds, and a snapshot, which keeps rows its source no longer has |
| `full refresh` | An incremental model |
| `rebuild` | Another built table or materialised view |
| `none` | A view, which holds no rows of its own |

Relations that share a short name are shown by their warehouse names.

## Values Konstruct shows

Only `konstruct verify` reads the warehouse's rows, and it never quotes sensitive values:

- `verify` itself reports which columns change, never a value.
- `verify --why` shows the source rows behind a value. It shows as `<masked: personal>` (the kinds of
  data) the value of every sensitive column in each source row; every row's share when any column the
  value is computed from is sensitive, even where the value is not (an aggregate over large groups);
  and the value itself when the column asked about is sensitive. The result's `masked` names what was
  masked.
- `verify --mutate` suggests no test that would quote a sensitive column's values: no
  `accepted_values`, `relationships` or range test on one, and no unit test built from the rows of a
  model that reads one.

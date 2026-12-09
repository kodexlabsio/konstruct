# Business Glossary

A glossary is a file of business terms that a team keeps outside `definitions.yml`, in a spreadsheet export, a data catalogue dump or a list of its own. Konstruct reads it as definitions: each entry becomes a term, the same kind of term `definitions.yml` gives, so [search](search.md), `konstruct define`, `konstruct explain` and the [ontology](ontology.md) see it. What a term is built from becomes edges between terms.

## Files

Name the files in `konstruct.toml`, or give them a conventional name and Konstruct finds them:

```toml
[glossary]
paths = ["glossary/terms.csv", "glossary/finance.jsonl"]   # files or directories
```

Without `paths`, every file named `glossary.jsonl`, `glossary.ndjson`, `glossary.yml`, `glossary.yaml`, `glossary.csv` or `glossary.tsv`, or ending in `.glossary.` and one of those extensions (`sales.glossary.csv`), is read. A directory in `paths` is searched for the same names. The format is the file's extension: `.jsonl` or `.ndjson`, `.yml` or `.yaml`, and `.csv` or `.tsv`. `konstruct status` lists the files found.

## Entries

| Field | Meaning |
|-------|---------|
| `name` (or `term`) | The term. Required. |
| `description` | What the term means. |
| `definition` | A longer or stricter wording. |
| `formula` | How it is computed, as text. It is added to the definition as `Formula: ...`. |
| `synonyms` (or `aliases`) | Other names, a list. |
| `acronym` (or `acronyms`) | A short name; it is a synonym. |
| `uses` | The names of the terms this one is built from, a list. |

An entry needs a name and at least one of `description`, `definition` and `formula`. Other fields are ignored. Names match without regard to case.

JSON Lines has one object a line:

```json
{"name": "Net revenue", "description": "Revenue less refunds.", "formula": "gross - refunds", "synonyms": ["NR"], "uses": ["Gross revenue", "Refunds"]}
```

YAML is a list of entries, or a mapping with the list under `terms`, `glossary` or `entries`:

```yaml
terms:
  - name: Net revenue
    description: Revenue less refunds.
    uses: [Gross revenue, Refunds]
```

CSV has a header of field names; its delimiter is the comma, semicolon, tab or bar the header uses most. In a CSV file the items of `synonyms`, `acronym` and `uses` are separated by semicolons.

## What is built from what

Each name in `uses` becomes a `relates_to` edge with the role `uses` from the term to the one it names, in `graph.json`. The term node also carries two attributes: `uses`, the names it uses directly, and `glossary`, the file it was read from. `uses` may name a term of `definitions.yml` too, and a name matches as a term's node id does (`Net-revenue` is `Net revenue`). These edges are not the related terms of `konstruct describe` and not the concept hierarchy.

`konstruct define` shows the terms a term uses (`built from`) and, from the `uses` edges, the further terms those are built from (`and so from`). That second list is worked out when you ask and is not stored, so `graph.json` grows with the glossary and no faster; for a term that uses so many others that the answer would be very large, it is left out.

## Problems

Nothing in a glossary stops a build. Each of these is a warning that names the file and line:

- a line, entry or record that cannot be read, or an entry without a name or any text;
- a `uses` that names no term, a term that uses itself, and a cycle of `uses` (shown as `A -> B -> A`);
- a name already defined earlier in the glossary: the first is kept;
- a name or synonym that `definitions.yml` already has: the `definitions.yml` term wins, and the glossary term is left out. A synonym that another term already has is not used.

A file is read up to 50 MB, an entry's text up to 20,000 characters, a name or a synonym up to 200 and a list up to 200 items, and a file gives at most 100,000 entries. Longer text is cut. The text kept from all the files together is held to about twice what was read: a YAML alias that stands for a large value many times stops the file there, with a problem. At most 500 problems are listed, with a count of the rest, and a name in a problem is cut at 60 characters.

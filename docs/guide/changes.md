# Changes and history

These pages cover what happens to the data stack over time: checking a change before it merges,
reading how a number's calculation changed across commits, explaining why a metric moved, keeping
sensitive data where it belongs, and repairing the SQL when a source table changes shape.

- [Review a change](reviewing-changes.md): compare a branch with its base column by column with
  `konstruct diff`, see which business numbers change meaning with `konstruct review`, check a change
  with `konstruct gate`, and pin what you read from another team with `konstruct lock`.
- [The GitHub Action](github-action.md): run the review on every pull request, post it as a comment
  and fail the check on a breaking change.
- [Reviews of public pull requests](review-gallery.md): what `konstruct review` prints on merged pull
  requests of public dbt projects.
- [History of formulas and metrics](release-notes.md): trace one column's formula with
  `konstruct history`, write release notes for a range of commits, follow the business model commit
  by commit with `konstruct timeline`, and measure each change on today's data.
- [Why a metric moved](whymoved.md): split a metric's change between two periods over the source
  rows, and find the part of the pipeline behind each piece.
- [Sensitive data and erasure](sensitivity.md): follow personal data through the lineage, stop a
  change from moving it somewhere new, and find every copy of one person's data.
- [Heal after a source changes shape](heal.md): rewrite the SQL that reads a renamed, rescaled, moved
  or recoded column, and prove the rewrite on synthetic data.

```{toctree}
:maxdepth: 1

reviewing-changes
github-action
review-gallery
release-notes
whymoved
sensitivity
heal
```

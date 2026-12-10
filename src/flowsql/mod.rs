//! What the readers of data-flow tools share (`src/alteryx/`, `src/informatica/`): the SQL they
//! write, and the parser of the expression languages they translate.
//!
//! A reader turns a workflow or a mapping into one `CREATE TABLE ... AS WITH ...` statement per
//! table it writes, each tool or transformation a common table expression over the ones that feed
//! it. Konstruct's SQL analysis then gives the written table its columns, its column lineage and
//! its formulas, exactly as it does for a dbt model, so nothing about lineage is implemented twice.

pub mod expr;
pub mod sql;

#[cfg(test)]
mod tests;

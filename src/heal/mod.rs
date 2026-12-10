//! `konstruct heal`: a source table changed shape (a column renamed, replaced by others, moved to a
//! joined table or recoded), and the SQL that reads it is rewritten to read the new shape and
//! give the answers it gave before.
//!
//! * [`grammar`] reads the text of the change into statements, bounded and exact.
//! * [`rewrite`] finds, in the text of a SQL file, every reference to a changed column (through
//!   the aliases and scopes of each `SELECT`, `Jinja` kept whole) and gives the edits that make the
//!   file read the new shape while every relation it builds keeps its column names and values.
//! * [`shape`] gives the SQL that turns a twin of the old shape into one of the new shape, and
//!   inverts the arithmetic of a replacement to fill the columns that replace the old one.
//!
//! The edits are applied, and the diff made, by [`crate::redefine::plan`]. Nothing here runs SQL or
//! touches a file: the Python side runs the project's models over a twin of each shape, in a
//! sandboxed DuckDB, and keeps only the edits that the run proves changed nothing.

pub mod grammar;
#[cfg(feature = "python")]
pub(crate) mod python;
pub mod rewrite;
pub mod shape;

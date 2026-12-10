//! The definition atlas: how the public data projects define a metric, and where a project's own
//! definition of it stands among them (the Rust side of `konstruct.analysis.atlas`).
//!
//! The atlas is a file of definitions read as structure, never as SQL: for each metric concept the
//! aggregation, what a ratio divides by, whether it counts distinct values, the conditions the rows
//! are restricted by, how NULL is handled, the grain, the joins and the fingerprint of the formula
//! under the identity test (`crate::identity`), each with the project it was read from. This module
//!
//! 1. names a metric by a [`concept::key`] and matches a project's metric to a concept of the atlas
//!    by that key, an alias, its head word or its meaning (`crate::vector::text`);
//! 2. clusters the definitions of a concept into variants ([`cluster`]): two are one variant when
//!    they have the same structure or the same formula fingerprint;
//! 3. says which variant a definition belongs to, how many projects use it, and how it differs
//!    from the most common one, in the words `konstruct conflicts` uses ([`diff`]);
//! 4. lists the nearest public projects ([`benchmark`]).

pub mod benchmark;
pub mod cluster;
pub mod concept;
pub mod diff;
pub mod model;
#[cfg(feature = "python")]
pub mod python;

pub use benchmark::benchmark;
pub use model::Atlas;

//! The world model as facts two builds are compared by, and the comparison (the Rust side of
//! `konstruct.semantics.world_facts`): the digest of each column's composed formula, the ids and
//! bounds of the conditions on a metric's rows, evidence without where it was found, the keys of
//! metrics that share a name, and what changed from one world to another.
//!
//! [`text`] holds what is plain text and runs without Python; the rest works on the graph and the
//! facts as Python holds them, and is exposed as `konstruct._core`'s `Formulas`, `world_diff` and
//! the functions beside it.

pub mod text;

#[cfg(feature = "python")]
mod compact;
#[cfg(feature = "python")]
mod diff;
#[cfg(feature = "python")]
mod formulas;
#[cfg(feature = "python")]
pub mod python;
#[cfg(feature = "python")]
mod world;

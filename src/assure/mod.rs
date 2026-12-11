//! An audit of a company's financial statement lines that a third party can check: every
//! conclusion computed and proved, none judged by a model (the Rust side of
//! `konstruct.analysis.assure`).
//!
//! 1. [`lines`] names the statement lines an audit asks for, which the Python side maps to the
//!    company's governed definitions and proves with `crate::proof`.
//! 2. [`mus`] is monetary unit sampling on a proof's Merkle sum tree: the sample size from the
//!    population, materiality and confidence, the seed from the commitment's root, the selection
//!    at a fixed interval (`crate::proof::sample::systematic`) and the projection of what the
//!    sample found to an upper misstatement limit.
//! 3. [`journal`] runs the journal entry tests over the journal's lines, and checks a flag again
//!    on the row an opening shows.
//! 4. [`open`] opens named rows of a commitment, and checks an opening against its proof.
//! 5. [`report`] assembles `assure.json` (the findings, the opinion, its id and its ed25519
//!    signature, in a domain of its own) and verifies one: every computation made again.
//!
//! `docs/guide/assure.md` describes what an audit establishes and what it does not.

pub mod journal;
pub mod lines;
pub mod mus;
pub mod open;
#[cfg(feature = "python")]
pub mod python;
pub mod report;
#[cfg(test)]
mod scale;

pub use crate::proof::Error;

/// The format of `assure.json`.
pub const FORMAT: &str = "konstruct-assure";
/// The version of `assure.json`, which readers of later versions accept every earlier one of.
pub const FORMAT_VERSION: u64 = 1;
/// The domain an audit file's signature is made in, so that it is never a proof's or a pack's.
pub const SIGNING_DOMAIN: &[u8] = b"konstruct-assure-v1\0";
/// The most bytes of an audit file this reads.
pub const MAX_FILE: usize = 64 << 20;

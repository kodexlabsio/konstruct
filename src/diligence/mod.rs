//! Diligence packs: a company's KPIs, each computed by its own code, proven over the rows behind
//! it, and set against the standard definition a counterparty (a lender, an acquirer, a board) expects
//! (the Rust side of `konstruct.analysis.diligence`).
//!
//! 1. [`catalogue`] holds the standard KPIs: what each means, the roles its standard definition
//!    reads (an amount, the kind of a charge, the recurring revenue a year ago and now), and the
//!    scenarios that tell definitions apart (a one-off charge, a downgrade, a new customer).
//! 2. [`bind`] finds the company's column for each role and the company's words for each kind.
//! 3. [`deviation`] runs each scenario through the company's own proven formula, with the
//!    evaluator of `crate::proof::expr`, and says where it gives another answer than the standard.
//! 4. [`pack`] assembles the manifest, `pack.json`: its id and its ed25519 signature, made with
//!    `crate::proof::sign` in a domain of its own.
//! 5. [`check`] is the counterparty's side: the pack's id and signature, each proof against the
//!    pack (its id, the figure, the definition's digest, the signer), the deviations recomputed
//!    from the proofs, and a verdict per KPI.
//!
//! `docs/guide/diligence.md` describes what a pack shows and what it does not.

pub mod bind;
pub mod catalogue;
pub mod check;
pub mod deviation;
pub mod pack;
#[cfg(feature = "python")]
pub mod python;

pub use crate::proof::Error;

/// The format of `pack.json`.
pub const FORMAT: &str = "konstruct-diligence-pack";
/// The version of `pack.json`, which readers of later versions accept every earlier one of.
pub const FORMAT_VERSION: u64 = 1;
/// The domain a pack's signature is made in, so that it is never a signature of a proof.
pub const SIGNING_DOMAIN: &[u8] = b"konstruct-diligence-pack-v1\0";
/// The most bytes of a pack this reads.
pub const PACK_MAX: usize = 16 << 20;

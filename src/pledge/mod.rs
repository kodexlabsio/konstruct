//! `konstruct pledge`: whether two lenders to the same borrower hold the same collateral, and how
//! much each advanced against it, learned without either showing the other its schedule.
//!
//! A borrower can pledge the same invoices, vehicles or equipment to more than one lender, and each
//! lender sees only its own book. This module reads a collateral schedule into assets, each known
//! by one or more keys ([`normalise`], [`schedule`]), and runs the private set intersection and
//! additive ElGamal sum of `crate::handshake` over them, counting assets rather than keys
//! ([`protocol`]). The files are its own ([`wire`], [`state`]), and the receipt is signed with
//! ed25519 by `crate::proof::sign` in a domain of its own for each role. Every file is read by
//! [`files`], which follows no link and reads no device or pipe.
//!
//! Semi-honest lenders are assumed, as for the handshake; `docs/guide/pledge.md` sets out what each
//! side learns and what a lender that chooses its inputs can learn.

pub mod files;
pub mod normalise;
pub mod protocol;
pub mod schedule;
pub mod state;
pub mod wire;

#[cfg(feature = "python")]
pub mod python;

pub use crate::handshake::Error;

//! `konstruct attest`: a period of Konstruct's agent runs gathered into one signed ledger that
//! anyone can verify without the run records, and sample with the numbers of the runs drawn opened.
//!
//! Every run of `konstruct ask`, `konstruct crew` and `konstruct agent` writes a run record to
//! `konstruct-out/runs/` ([`record`]): the run's receipt with its secrets taken out, the kind of
//! run, when it was issued, the measured part of the receipt, and digests that seal both. A ledger ([`ledger`]) reads every record of a period, computes from
//! each its measures ([`record::measure`]: the numbers it stated, those traced to a computed query,
//! those the answer guard refused, the claims the Auditor passed and struck, the definitions it
//! cited with their digests then, and the money at stake), and commits to them in a Merkle sum
//! tree ([`tree`]) whose every node carries the totals beneath it and the money at stake as its
//! mass. The head of the ledger (the period, how many files were found, read, left out and why,
//! the totals, the rates and the root) is signed with ed25519 in its own domain.
//!
//! A third party draws a sample of runs from the root and a seed it chooses after it receives the
//! ledger ([`sample`]): by money at stake, with the systematic selection of monetary unit sampling
//! that `konstruct assure` uses, or uniformly. Each sampled run travels with its measured part (the
//! numbers it stated, the cells they read, the definitions and the verdicts) and its path to the
//! root, so it can be checked against the signed head, and its measures computed again, without the
//! other records; the rest of its record stays behind a digest unless the whole record is asked for.
//!
//! Records and ledgers come from someone else: every file is read without following a link, as a
//! regular file, within a size cap and a deadline ([`files`]), as JSON that refuses a key given
//! twice ([`json`]), and a ledger or a sample must be written exactly as Konstruct writes one.

pub mod files;
pub mod json;
pub mod ledger;
pub mod record;
pub mod sample;
pub mod time;
pub mod tree;

#[cfg(feature = "python")]
pub mod python;

#[cfg(test)]
mod tests;

pub use crate::handshake::Error;

/// What a ledger and a sample say they are.
pub const FORMAT: &str = "konstruct-attest";
/// The version of the ledger and sample files. It changes only when a file's meaning does.
pub const FORMAT_VERSION: u64 = 1;
/// The domain a ledger's signature is made in, so that it is never a signature of a proof, a
/// diligence pack or a pledge receipt.
pub const SIGNING_DOMAIN: &[u8] = b"konstruct-attest-ledger-v1\0";
/// The longest label a record may give (a status, a definition's name, a fact's key).
pub const MAX_LABEL: usize = 200;

/// Whether `text` is a label a ledger may hold: not empty, at most [`MAX_LABEL`] bytes, and shown
/// as it is written, with no control, format or separator character that could reorder or hide
/// what a terminal or a page prints of it.
pub fn label(text: &str) -> bool {
    !text.is_empty() && text.len() <= MAX_LABEL && crate::handshake::wire::shown_as_written(text)
}

/// Lower-case hexadecimal of exactly `len` bytes.
pub fn is_hex(text: &str, len: usize) -> bool {
    text.len() == len * 2 && text.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// Money in cents as a plain decimal with two places, as the files hold it.
pub fn cents_text(cents: u128) -> String {
    format!("{}.{:02}", cents / 100, cents % 100)
}

/// Money as [`cents_text`] writes it, back to cents; nothing else is read.
pub fn cents_of(text: &str) -> Option<u128> {
    let (whole, part) = text.split_once('.')?;
    if whole.is_empty()
        || part.len() != 2
        || !whole.bytes().all(|b| b.is_ascii_digit())
        || !part.bytes().all(|b| b.is_ascii_digit())
        || (whole.len() > 1 && whole.starts_with('0'))
        || whole.len() > 37
    {
        return None;
    }
    let whole: u128 = whole.parse().ok()?;
    let part: u128 = part.parse().ok()?;
    whole.checked_mul(100)?.checked_add(part)
}

/// `part` of `whole` as a decimal fraction with four places, rounded half up, or `None` when
/// `whole` is 0. Integer arithmetic only, so every verifier computes the same text.
pub fn rate(part: u64, whole: u64) -> Option<String> {
    if whole == 0 {
        return None;
    }
    let scaled = (u128::from(part) * 20_000 + u128::from(whole)) / (2 * u128::from(whole));
    Some(format!("{}.{:04}", scaled / 10_000, scaled % 10_000))
}

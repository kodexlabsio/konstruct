//! `konstruct handshake`: a private data handshake between two organisations, as three files
//! that travel over any channel and no third party.
//!
//! The protocol is private set intersection by commutative blinding on ristretto255, with an
//! optional sum over the overlap under additive ElGamal ([`elgamal`]):
//!
//! 1. The starter hashes each normalised identifier to the group, multiplies it by a secret scalar
//!    `a` and shuffles: the **offer**.
//! 2. The answerer multiplies the offer's points by its own secret `b` and shuffles them, and
//!    sends its own identifiers blinded by `b`, shuffled: the **answer**. With a sum, each of its
//!    identifiers carries the identifier's value encrypted under the answerer's key.
//! 3. The starter multiplies the answerer's points by `a`. A point it holds twice (`ab` times the
//!    identifier's point) marks an identifier both sides hold; how many are is the result. The
//!    starter adds the ciphertexts of those, re-randomises the total and may send it, with the
//!    count, as a **receipt**; the answerer decrypts the total.
//!
//! Semi-honest parties are assumed; the threat model is in `docs/guide/handshake.md`. Everything a
//! file from the other side says is untrusted: files are read with a size cap, every point is
//! checked, every count is bounded and a deadline stops the work.
//!
//! This module holds all of the work: the normalisation of identifiers ([`normalise`]), the
//! group ([`group`]), the ciphertexts ([`elgamal`]), the files ([`wire`]) and the three steps
//! ([`protocol`]). Python reads the rows and writes the files.

pub mod base64;
pub mod elgamal;
pub mod group;
pub mod normalise;
pub mod protocol;
pub mod random;
pub mod state;
pub mod wire;

#[cfg(feature = "python")]
pub mod python;

use std::fmt;

/// The most identifiers a set may hold, padding included, in a file read or written.
pub const MAX_SET: usize = 1 << 22;
/// The largest handshake file read, in bytes: three lists of [`MAX_SET`] points as base64, and
/// the little else a file holds.
pub const MAX_FILE_BYTES: u64 = 640 * 1024 * 1024;
/// The longest an offer may be valid for, in seconds.
pub const MAX_VALIDITY: u64 = 31 * 24 * 3600;
/// How far ahead of this machine's clock a file's creation time may be, in seconds.
pub const CLOCK_SKEW: u64 = 24 * 3600;

/// Why a step was refused. The code names the kind for callers that tell them apart; the message
/// says what to do.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Error {
    /// A file that is not a handshake file of a format this version reads, or is inconsistent.
    Malformed(String),
    /// A point that is not a valid ristretto255 encoding, is the identity or is repeated.
    InvalidPoint(String),
    /// A file or a set past a size cap.
    TooLarge(String),
    /// The work took longer than the deadline.
    Deadline,
    /// An offer or answer past its time, or from the future.
    Expired(String),
    /// A file that answers a different offer, or settings that disagree.
    Mismatch(String),
    /// A sum that does not fit what the ciphertexts can carry.
    Bound(String),
    /// A step refused by policy: a set too small to be asked about, say.
    Refused(String),
    /// The state file is missing, exists already, or is readable by others.
    State(String),
    /// A file that could not be read or written.
    Io(String),
    /// A value the caller gave that cannot be used.
    Input(String),
    /// The operating system gave no randomness.
    Random(String),
}

impl Error {
    /// A short stable name for the kind of refusal.
    pub fn code(&self) -> &'static str {
        match self {
            Error::Malformed(_) => "malformed",
            Error::InvalidPoint(_) => "invalid_point",
            Error::TooLarge(_) => "too_large",
            Error::Deadline => "deadline",
            Error::Expired(_) => "expired",
            Error::Mismatch(_) => "mismatch",
            Error::Bound(_) => "bound",
            Error::Refused(_) => "refused",
            Error::State(_) => "state",
            Error::Io(_) => "io",
            Error::Input(_) => "input",
            Error::Random(_) => "random",
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Deadline => f.write_str("the handshake ran past its deadline"),
            Error::Malformed(m)
            | Error::InvalidPoint(m)
            | Error::TooLarge(m)
            | Error::Expired(m)
            | Error::Mismatch(m)
            | Error::Bound(m)
            | Error::Refused(m)
            | Error::State(m)
            | Error::Io(m)
            | Error::Input(m)
            | Error::Random(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for Error {}

/// Seconds since the Unix epoch.
pub fn now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_secs())
}

/// Lower-case hexadecimal.
pub fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(DIGITS[usize::from(b >> 4)] as char);
        out.push(DIGITS[usize::from(b & 15)] as char);
    }
    out
}

/// Bytes from lower-case hexadecimal of exactly `len` bytes.
pub fn unhex(text: &str, len: usize, what: &str) -> Result<Vec<u8>, Error> {
    let bytes = text.as_bytes();
    if bytes.len() != len * 2 {
        return Err(Error::Malformed(format!(
            "{what} must be {} hexadecimal characters",
            len * 2
        )));
    }
    let digit = |c: u8| match c {
        b'0'..=b'9' => Some(c - b'0'),
        b'a'..=b'f' => Some(c - b'a' + 10),
        _ => None,
    };
    bytes
        .as_chunks::<2>()
        .0
        .iter()
        .map(|pair| match (digit(pair[0]), digit(pair[1])) {
            (Some(high), Some(low)) => Ok(high << 4 | low),
            _ => Err(Error::Malformed(format!(
                "{what} is not lower-case hexadecimal"
            ))),
        })
        .collect()
}

/// The SHA-256 of `bytes`, in hexadecimal.
pub fn sha256_hex(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    hex(&Sha256::digest(bytes))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hex_round_trips_and_refuses_the_wrong_length_or_case() {
        let bytes = [0u8, 1, 0xab, 0xff];
        assert_eq!(unhex(&hex(&bytes), 4, "x").unwrap(), bytes);
        assert!(unhex("ABCD", 2, "x").is_err());
        assert!(unhex("abc", 2, "x").is_err());
        assert!(unhex("zz", 1, "x").is_err());
    }

    #[test]
    fn sha256_matches_the_known_answer() {
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }
}

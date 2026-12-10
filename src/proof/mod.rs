//! Verifiable metrics: a proof that a published number was computed by its declared formula
//! over specific rows, which anyone can check without the warehouse.
//!
//! A proof commits to the source rows that make up a metric in a Merkle sum tree ([`tree`]):
//! every leaf is the canonical encoding ([`value`]) of the source rows behind one input row of
//! the step that computes the metric, together with that row's share of each aggregate, and
//! every node holds the partial aggregates of its leaves. The root therefore commits to the rows
//! and to what they add up to, which [`audit`] checks against the stated result. An auditor then
//! draws a random sample from a seed of their own choosing ([`sample`]), the holder opens those
//! leaves with their paths, and the auditor checks each against the root and, with the
//! formula's own text ([`expr`]), recomputes the row's share and the filters that admit it.
//! `docs/guide/proofs.md` is the protocol.

#[cfg(test)]
mod attacks;
pub mod audit;
pub mod commit;
pub mod expr;
#[cfg(test)]
mod flow;
#[cfg(test)]
mod forgers;
#[cfg(feature = "python")]
pub mod python;
pub mod sample;
pub mod sign;
pub mod tree;
pub mod value;

use std::fmt;

use serde_json::Value as Json;

/// What went wrong, as a message for the person reading it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Error(pub String);

/// Runs `work`, turning a panic into an error: the files these functions read are the other
/// party's, so a hostile one must be refused, never a crash.
pub fn guarded<T>(work: impl FnOnce() -> Result<T, Error>) -> Result<T, Error> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(work)).unwrap_or_else(|_| {
        Err(Error::new(
            "internal error while reading the proof: this is a bug in Konstruct, and the file is refused",
        ))
    })
}

impl Error {
    pub fn new(message: impl Into<String>) -> Error {
        Error(message.into())
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Error {}

/// The version of the proof format, which readers of later formats accept every earlier of.
pub const FORMAT_VERSION: u64 = 1;

/// `json` as one line with its keys in byte order: the form that digests and signatures cover.
pub fn canonical(json: &Json) -> String {
    let mut out = String::new();
    write_canonical(json, &mut out);
    out
}

fn write_canonical(json: &Json, out: &mut String) {
    match json {
        Json::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort_by(|a, b| a.as_bytes().cmp(b.as_bytes()));
            out.push('{');
            for (i, key) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                out.push_str(&serde_json::to_string(key).expect("a string"));
                out.push(':');
                write_canonical(&map[key], out);
            }
            out.push('}');
        }
        Json::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_canonical(item, out);
            }
            out.push(']');
        }
        other => out.push_str(&other.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_json_sorts_keys_at_every_depth() {
        let json: Json = serde_json::from_str(r#"{"b":[{"z":1,"a":"x"}],"a":null}"#).unwrap();
        assert_eq!(canonical(&json), r#"{"a":null,"b":[{"a":"x","z":1}]}"#);
    }
}

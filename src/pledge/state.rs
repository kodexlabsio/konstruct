//! The local state of a pledge check in progress: the secret only this side knows and what it must
//! remember to check the next file, in a file created new with mode 0600 and destroyed when the
//! check finishes. The file is made, read and destroyed by `crate::handshake::state`.
//!
//! With the consent to reveal matches, the starter's state also keeps which of its rows each
//! point of the offer stands for, and each row's amount, so that it can name its own shared
//! assets once it has the answer. That is the starter's own schedule, kept on its own machine.

use curve25519_dalek::scalar::Scalar;
use serde_json::Value;
use zeroize::Zeroizing;

use super::normalise::KeyKind;
use super::wire::{FORMAT, FORMAT_VERSION, decode_u32s, decode_u64s, encode_u32s, encode_u64s};
use crate::handshake::wire::{Doc, quoted};
use crate::handshake::{Error, MAX_SET, hex, unhex};

/// The largest state file read: the offer's order and the rows' amounts at the most points a
/// pledge exchanges, as base64.
pub const MAX_STATE_BYTES: u64 = 128 * 1024 * 1024;

/// A point of the offer that stands for no row: padding.
pub const PADDING: u32 = u32::MAX;

/// Which side a state belongs to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    Starter,
    Answerer,
}

/// What the starter remembers of its own rows, with the consent to reveal matches.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Rows {
    /// For each point of the offer, in its order: the asset's index `<< 4 | ` the key's position
    /// among the kinds, or [`PADDING`].
    pub positions: Vec<u32>,
    /// Each asset's row in the schedule.
    pub rows: Vec<u32>,
    /// Each asset's amount advanced, when the schedule gave amounts.
    pub amounts: Option<Vec<u64>>,
}

/// What a side must remember between its steps.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct State {
    pub role: Role,
    pub offer: String,
    pub offer_digest: String,
    pub answer_digest: Option<String>,
    pub expires: u64,
    /// The starter's blinding scalar, or the answerer's decryption key.
    pub secret: Zeroizing<Scalar>,
    /// The starter's minimum overlap (starter), or the threshold a receipt must name: the larger
    /// of the offer's minimum and this side's (answerer).
    pub min_overlap: u64,
    /// How many points the offer holds.
    pub sent: u64,
    /// The assets this side sent (answerer) or offered keys of (starter), before padding: a
    /// receipt cannot count more of them as shared.
    pub assets: u64,
    /// The key the offer named for the starter's signature.
    pub starter_key: [u8; 32],
    /// The kinds of key the starter offered (starter), or compared on (answerer).
    pub kinds: Vec<KeyKind>,
    /// Asked for (starter) or consented to (answerer).
    pub reveal: bool,
    /// The starter asked for a sum; the answerer sent one.
    pub sum: bool,
    pub scale: u32,
    pub borrower: Option<String>,
    pub starter_facility: Option<String>,
    pub answerer_facility: Option<String>,
    pub starter_commitment: String,
    /// The answerer's commitment (answerer only; the starter reads it from the answer).
    pub answerer_commitment: Option<String>,
    pub rows: Option<Rows>,
}

fn text_or_null(value: Option<&String>) -> String {
    value.map_or_else(|| "null".into(), |s| quoted(s))
}

impl State {
    /// The state's text, written into one buffer that is cleared when it is dropped: the room for
    /// all of it is reserved first, so the secret is never left behind in a buffer that grew.
    pub fn to_text(&self) -> Zeroizing<String> {
        use std::fmt::Write as _;
        let kinds: Vec<String> = self.kinds.iter().map(|k| quoted(k.name())).collect();
        let rows = match &self.rows {
            None => "null".to_owned(),
            Some(rows) => format!(
                "{{\"positions\": {}, \"rows\": {}, \"amounts\": {}}}",
                quoted(&encode_u32s(&rows.positions)),
                quoted(&encode_u32s(&rows.rows)),
                rows.amounts
                    .as_ref()
                    .map_or_else(|| "null".into(), |a| quoted(&encode_u64s(a)))
            ),
        };
        let mut out = Zeroizing::new(String::with_capacity(rows.len() + 8192));
        let role = match self.role {
            Role::Starter => "starter",
            Role::Answerer => "answerer",
        };
        let secret = self.secret.as_bytes();
        // Writing to a String cannot fail.
        let _ = write!(
            out,
            "{{\n  \"format\": {},\n  \"format_version\": {FORMAT_VERSION},\n  \"kind\": \"state\",\n  \
             \"role\": {},\n  \"offer\": {},\n  \"offer_digest\": {},\n  \"answer_digest\": {},\n  \
             \"expires\": {},\n  \"secret\": \"",
            quoted(FORMAT),
            quoted(role),
            quoted(&self.offer),
            quoted(&self.offer_digest),
            text_or_null(self.answer_digest.as_ref()),
            self.expires,
        );
        for byte in secret {
            let _ = write!(out, "{byte:02x}");
        }
        let _ = write!(
            out,
            "\",\n  \"min_overlap\": {},\n  \"sent\": {},\n  \"assets\": {},\n  \
             \"starter_key\": {},\n  \"kinds\": [{}],\n  \"reveal_matches\": {},\n  \"sum\": {},\n  \
             \"scale\": {},\n  \"borrower\": {},\n  \"starter_facility\": {},\n  \
             \"answerer_facility\": {},\n  \"starter_commitment\": {},\n  \
             \"answerer_commitment\": {},\n  \"rows\": {}\n}}\n",
            self.min_overlap,
            self.sent,
            self.assets,
            quoted(&hex(&self.starter_key)),
            kinds.join(", "),
            self.reveal,
            self.sum,
            self.scale,
            text_or_null(self.borrower.as_ref()),
            text_or_null(self.starter_facility.as_ref()),
            text_or_null(self.answerer_facility.as_ref()),
            quoted(&self.starter_commitment),
            text_or_null(self.answerer_commitment.as_ref()),
            rows,
        );
        out
    }

    /// # Errors
    ///
    /// [`Error::State`] when the text is not a pledge state this version wrote.
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        let bad = |e: Error| Error::State(format!("the state file is not usable: {e}"));
        let mut doc =
            Doc::expect_as(bytes, FORMAT, FORMAT_VERSION, "pledge", "state").map_err(bad)?;
        // Taken out of the document, so that the one copy of it the parser made is cleared.
        let secret_text = match doc.map.remove("secret") {
            Some(Value::String(s)) => Zeroizing::new(s),
            _ => {
                return Err(bad(Error::Malformed(
                    "\"secret\" is missing or not text".into(),
                )));
            }
        };
        let raw = Zeroizing::new(unhex(&secret_text, 32, "secret").map_err(bad)?);
        let mut bytes = Zeroizing::new([0u8; 32]);
        bytes.copy_from_slice(&raw);
        let secret = Option::<Scalar>::from(Scalar::from_canonical_bytes(*bytes))
            .ok_or_else(|| Error::State("the state's secret is not a scalar".into()))?;
        let role = match doc.raw_text("role").map_err(bad)? {
            "starter" => Role::Starter,
            "answerer" => Role::Answerer,
            _ => return Err(Error::State("the state file names no role".into())),
        };
        let flag = |name: &str| match doc.map.get(name) {
            Some(Value::Bool(b)) => Ok(*b),
            _ => Err(bad(Error::Malformed(format!("\"{name}\" is not a flag")))),
        };
        let optional_digest = |name: &str| match doc.map.get(name) {
            None | Some(Value::Null) => Ok(None),
            Some(_) => doc.digest(name).map(Some).map_err(bad),
        };
        let kinds = match doc.map.get("kinds") {
            Some(Value::Array(items)) => items
                .iter()
                .map(|v| v.as_str().and_then(KeyKind::parse))
                .collect::<Option<Vec<_>>>()
                .ok_or_else(|| Error::State("the state names an unknown kind of key".into()))?,
            _ => return Err(Error::State("the state names no kinds of key".into())),
        };
        let rows = match doc.map.get("rows") {
            None | Some(Value::Null) => None,
            Some(Value::Object(map)) => {
                let inner = Doc { map: map.clone() };
                let limit = MAX_SET;
                Some(Rows {
                    positions: decode_u32s(
                        inner.raw_text("positions").map_err(bad)?,
                        limit,
                        "positions",
                    )
                    .map_err(bad)?,
                    rows: decode_u32s(inner.raw_text("rows").map_err(bad)?, limit, "rows")
                        .map_err(bad)?,
                    amounts: match inner.map.get("amounts") {
                        None | Some(Value::Null) => None,
                        Some(_) => Some(
                            decode_u64s(inner.raw_text("amounts").map_err(bad)?, limit, "amounts")
                                .map_err(bad)?,
                        ),
                    },
                })
            }
            Some(_) => return Err(Error::State("the state's rows are not an object".into())),
        };
        Ok(State {
            role,
            offer: doc.id("offer").map_err(bad)?,
            offer_digest: doc.digest("offer_digest").map_err(bad)?,
            answer_digest: optional_digest("answer_digest")?,
            expires: doc.number("expires").map_err(bad)?,
            secret: Zeroizing::new(secret),
            min_overlap: doc.number("min_overlap").map_err(bad)?,
            sent: doc.number("sent").map_err(bad)?,
            assets: doc.number("assets").map_err(bad)?,
            starter_key: unhex(doc.raw_text("starter_key").map_err(bad)?, 32, "starter_key")
                .map_err(bad)?
                .try_into()
                .map_err(|_| Error::State("the state's starter key is not 32 bytes".into()))?,
            kinds,
            reveal: flag("reveal_matches")?,
            sum: flag("sum")?,
            scale: u32::try_from(doc.number("scale").map_err(bad)?)
                .map_err(|_| Error::State("the state's scale is too large".into()))?,
            borrower: doc.optional_text("borrower").map_err(bad)?,
            starter_facility: doc.optional_text("starter_facility").map_err(bad)?,
            answerer_facility: doc.optional_text("answerer_facility").map_err(bad)?,
            starter_commitment: doc.digest("starter_commitment").map_err(bad)?,
            answerer_commitment: optional_digest("answerer_commitment")?,
            rows,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_state_round_trips_with_and_without_rows() {
        let mut state = State {
            role: Role::Starter,
            offer: "00".repeat(16),
            offer_digest: "11".repeat(32),
            answer_digest: None,
            expires: 99,
            secret: crate::handshake::random::scalar().unwrap(),
            min_overlap: 1,
            sent: 3,
            assets: 2,
            starter_key: [6u8; 32],
            kinds: vec![KeyKind::Vin, KeyKind::Invoice],
            reveal: true,
            sum: true,
            scale: 2,
            borrower: Some("B".into()),
            starter_facility: None,
            answerer_facility: None,
            starter_commitment: "22".repeat(32),
            answerer_commitment: None,
            rows: Some(Rows {
                positions: vec![1 << 4, PADDING, 1],
                rows: vec![4, 9],
                amounts: Some(vec![100, 250]),
            }),
        };
        assert_eq!(State::parse(state.to_text().as_bytes()).unwrap(), state);
        state.rows = None;
        state.role = Role::Answerer;
        state.answer_digest = Some("33".repeat(32));
        assert_eq!(State::parse(state.to_text().as_bytes()).unwrap(), state);
        let handshake = state
            .to_text()
            .replace("konstruct-pledge", "konstruct-handshake");
        assert!(matches!(
            State::parse(handshake.as_bytes()),
            Err(Error::State(_))
        ));
    }
}

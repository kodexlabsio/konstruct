//! The files of a pledge check: the offer, the answer and the signed receipt, as JSON with a
//! `format_version`, each list of points as one base64 string, every field checked as it is read.
//!
//! The receipt is what a credit committee keeps: the count of shared assets and what each side
//! agreed to, bound to the offer and the answer by their digests and signed with ed25519 by the
//! starter and, once it has checked it, the answerer. It holds no identifier: counts, labels the
//! lenders chose, commitments to their schedules and, with a sum, one ciphertext.

use std::collections::BTreeMap;

use serde_json::Value;

use crate::handshake::wire::{Doc, Object, quoted};
use crate::handshake::{Error, MAX_SET, MAX_VALIDITY, base64, hex, sha256_hex, unhex};

use super::normalise::KeyKind;

/// What every file says it is.
pub const FORMAT: &str = "konstruct-pledge";
/// The version of the files this reads and writes. It changes only when a file's meaning does.
pub const FORMAT_VERSION: u64 = 1;
/// The domain a receipt's signature is made in, so that it is never a signature of a proof or a
/// diligence pack. The role follows it, so that a starter's signature is never an answerer's.
pub const SIGNING_DOMAIN: &[u8] = b"konstruct-pledge-receipt-v1\0";
/// The latest time a file may name, 9999-12-31 23:59:59 UTC: past it a time cannot be written as a
/// date.
pub const MAX_TIME: u64 = 253_402_300_799;
/// The largest receipt read: it holds counts, labels, two commitments, a sum and two signatures.
pub const MAX_RECEIPT_BYTES: u64 = 64 * 1024;

/// The domain a `role`'s signature of a receipt is made in.
pub fn signing_domain(role: &str) -> Vec<u8> {
    let mut domain = SIGNING_DOMAIN.to_vec();
    domain.extend_from_slice(role.as_bytes());
    domain.push(0);
    domain
}

fn time(doc: &Doc, name: &str) -> Result<u64, Error> {
    doc.bounded(name, 0, MAX_TIME)
}

fn key(doc: &Doc, name: &str) -> Result<[u8; 32], Error> {
    unhex(doc.raw_text(name)?, 32, name)?
        .try_into()
        .map_err(|_| Error::Malformed(format!("\"{name}\" is not a public key")))
}

fn doc(bytes: &[u8], kind: &str) -> Result<Doc, Error> {
    Doc::expect_as(bytes, FORMAT, FORMAT_VERSION, "pledge", kind)
}

fn object(kind: &str) -> Object {
    Object::new_as(FORMAT, FORMAT_VERSION, kind)
}

/// The kind of a file, by its header, before the rest is read.
pub fn kind_of(bytes: &[u8]) -> Result<String, Error> {
    let doc = Doc::parse_as(bytes, FORMAT, FORMAT_VERSION, "pledge")?;
    Ok(doc.text("kind")?.to_owned())
}

/// The starter's offer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Offer {
    pub id: String,
    pub created: u64,
    pub expires: u64,
    /// Who the lenders lend to, as the starter names it.
    pub borrower: Option<String>,
    /// The starter's facility, as it names it.
    pub facility: Option<String>,
    /// The kinds of key the starter's points are made of.
    pub kinds: Vec<KeyKind>,
    /// Whether the answerer is asked for its amounts advanced, encrypted.
    pub sum: bool,
    /// Whether the starter asks to learn which of its own assets are shared.
    pub reveal: bool,
    pub min_overlap: u64,
    pub pad: u64,
    /// The starter's commitment to its schedule.
    pub commitment: String,
    /// The ed25519 public key the starter will sign the receipt with: the answerer countersigns a
    /// receipt only if this key signed it.
    pub starter_key: [u8; 32],
    /// The starter's keys, blinded by its secret, padded and shuffled.
    pub points: Vec<[u8; 32]>,
}

/// The public key and unit of the encrypted amounts in an answer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SumPart {
    pub scale: u32,
    pub public: [u8; 32],
}

/// The answerer's answer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Answer {
    pub offer: String,
    pub offer_digest: String,
    pub created: u64,
    pub facility: Option<String>,
    /// The kinds of key each asset's points are, in order: the answerer's keys of the kinds the
    /// offer holds too.
    pub kinds: Vec<KeyKind>,
    /// The answerer's consent to the starter learning which of its own assets are shared.
    pub reveal: bool,
    pub min_overlap: u64,
    pub pad: u64,
    pub sum: Option<SumPart>,
    pub commitment: String,
    /// The offer's points blinded again: in the offer's order with consent, shuffled without.
    pub blinded: Vec<[u8; 32]>,
    /// The answerer's assets, `kinds.len()` points each, blinded, padded and shuffled by asset.
    pub points: Vec<[u8; 32]>,
    /// With a sum, each asset's amount advanced, encrypted: the first and second halves.
    pub first: Vec<[u8; 32]>,
    pub second: Vec<[u8; 32]>,
}

impl Answer {
    /// How many assets the answer holds, padding included.
    pub fn assets(&self) -> usize {
        self.points.len() / self.kinds.len().max(1)
    }
}

/// One party's signature of a receipt.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Signature {
    /// `starter` or `answerer`.
    pub role: String,
    pub public: [u8; 32],
    pub signature: [u8; 64],
}

/// The receipt: what the check found, as both lenders sign it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Receipt {
    pub offer: String,
    pub offer_digest: String,
    pub answer_digest: String,
    /// The key the offer named, which the starter's signature must be made with.
    pub starter_key: [u8; 32],
    pub created: u64,
    pub borrower: Option<String>,
    pub starter_facility: Option<String>,
    pub answerer_facility: Option<String>,
    /// The kinds of key the answerer's assets were compared on.
    pub kinds: Vec<KeyKind>,
    /// The larger of the two sides' minimum overlaps.
    pub threshold: u64,
    pub withheld: bool,
    /// The answerer's assets that share at least one key with the starter's schedule.
    pub count: Option<u64>,
    /// Of those, how many share a key of each kind (an asset can count under several); `None`
    /// for a kind whose count is below the threshold and so withheld.
    pub by_kind: BTreeMap<String, Option<u64>>,
    /// Whether both sides consented to the starter learning which of its assets are shared.
    pub reveal: bool,
    /// With that consent, how many of the starter's assets are shared.
    pub starter_count: Option<u64>,
    pub starter_commitment: String,
    pub answerer_commitment: String,
    /// The encrypted total of the answerer's amounts over its shared assets.
    pub sum: Option<([u8; 32], [u8; 32])>,
    /// The SHA-256 of the receipt's text up to its signatures, which every signature covers.
    pub id: String,
    pub signatures: Vec<Signature>,
}

fn kinds_json(kinds: &[KeyKind]) -> String {
    let names: Vec<String> = kinds.iter().map(|k| quoted(k.name())).collect();
    format!("[{}]", names.join(", "))
}

fn optional_text(o: &mut Object, name: &str, value: Option<&String>) {
    match value {
        Some(text) => o.text(name, text),
        None => o.null(name),
    }
}

fn read_kinds(doc: &Doc, name: &str) -> Result<Vec<KeyKind>, Error> {
    let Some(Value::Array(items)) = doc.map.get(name) else {
        return Err(Error::Malformed(format!("\"{name}\" must be a list")));
    };
    if items.is_empty() || items.len() > KeyKind::ALL.len() {
        return Err(Error::Malformed(format!(
            "\"{name}\" must name one to {} kinds of key",
            KeyKind::ALL.len()
        )));
    }
    let mut out = Vec::with_capacity(items.len());
    for item in items {
        let kind = item
            .as_str()
            .and_then(KeyKind::parse)
            .ok_or_else(|| Error::Malformed(format!("\"{name}\" names an unknown kind of key")))?;
        if out.contains(&kind) {
            return Err(Error::Malformed(format!("\"{name}\" names a kind twice")));
        }
        out.push(kind);
    }
    Ok(out)
}

fn read_flag(doc: &Doc, name: &str) -> Result<bool, Error> {
    match doc.map.get(name) {
        Some(Value::Bool(b)) => Ok(*b),
        _ => Err(Error::Malformed(format!(
            "\"{name}\" must be true or false"
        ))),
    }
}

fn read_optional_count(doc: &Doc, name: &str) -> Result<Option<u64>, Error> {
    match doc.map.get(name) {
        None | Some(Value::Null) => Ok(None),
        Some(_) => doc.bounded(name, 0, MAX_SET as u64).map(Some),
    }
}

fn read_sum_part(doc: &Doc) -> Result<Option<SumPart>, Error> {
    match doc.map.get("sum") {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Object(inner)) => {
            let inner = Doc { map: inner.clone() };
            let public = unhex(inner.text("public")?, 32, "the public key")?;
            Ok(Some(SumPart {
                scale: u32::try_from(inner.bounded("scale", 0, 12)?).unwrap_or(0),
                public: public
                    .try_into()
                    .map_err(|_| Error::Malformed("bad key".into()))?,
            }))
        }
        Some(_) => Err(Error::Malformed("\"sum\" must be an object or null".into())),
    }
}

impl Offer {
    pub fn to_text(&self) -> String {
        let mut o = object("offer");
        o.text("id", &self.id);
        o.number("created", self.created);
        o.number("expires", self.expires);
        optional_text(&mut o, "borrower", self.borrower.as_ref());
        optional_text(&mut o, "facility", self.facility.as_ref());
        o.raw("kinds", &kinds_json(&self.kinds));
        o.flag("sum", self.sum);
        o.flag("reveal_matches", self.reveal);
        o.number("min_overlap", self.min_overlap);
        o.number("pad", self.pad);
        o.text("commitment", &self.commitment);
        o.text("starter_key", &hex(&self.starter_key));
        o.points("points", &self.points);
        o.finish()
    }

    /// # Errors
    ///
    /// [`Error::Malformed`] or [`Error::TooLarge`] for a file that is not an offer of this format,
    /// is inconsistent or is too large.
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        let doc = doc(bytes, "offer")?;
        let created = time(&doc, "created")?;
        let expires = time(&doc, "expires")?;
        if expires <= created || expires - created > MAX_VALIDITY {
            return Err(Error::Malformed(
                "the offer's validity is not between zero and 31 days".into(),
            ));
        }
        Ok(Offer {
            id: doc.id("id")?,
            created,
            expires,
            borrower: doc.optional_text("borrower")?,
            facility: doc.optional_text("facility")?,
            kinds: read_kinds(&doc, "kinds")?,
            sum: read_flag(&doc, "sum")?,
            reveal: read_flag(&doc, "reveal_matches")?,
            min_overlap: doc.bounded("min_overlap", 1, MAX_SET as u64)?,
            pad: doc.bounded("pad", 1, MAX_SET as u64)?,
            commitment: doc.digest("commitment")?,
            starter_key: key(&doc, "starter_key")?,
            points: doc.points("points", 1)?,
        })
    }
}

impl Answer {
    pub fn to_text(&self) -> String {
        let mut o = object("answer");
        o.text("offer", &self.offer);
        o.text("offer_digest", &self.offer_digest);
        o.number("created", self.created);
        optional_text(&mut o, "facility", self.facility.as_ref());
        o.raw("kinds", &kinds_json(&self.kinds));
        o.flag("reveal_matches", self.reveal);
        o.number("min_overlap", self.min_overlap);
        o.number("pad", self.pad);
        match &self.sum {
            Some(sum) => o.raw(
                "sum",
                &format!(
                    "{{\"scale\": {}, \"public\": {}}}",
                    sum.scale,
                    quoted(&hex(&sum.public))
                ),
            ),
            None => o.null("sum"),
        }
        o.text("commitment", &self.commitment);
        o.points("blinded", &self.blinded);
        o.points("points", &self.points);
        if self.sum.is_some() {
            o.points("first", &self.first);
            o.points("second", &self.second);
        }
        o.finish()
    }

    /// # Errors
    ///
    /// As [`Offer::parse`], and for lists whose lengths disagree.
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        let doc = doc(bytes, "answer")?;
        let kinds = read_kinds(&doc, "kinds")?;
        let sum = read_sum_part(&doc)?;
        let points = doc.points("points", kinds.len())?;
        if points.len() % kinds.len() != 0 {
            return Err(Error::Malformed(format!(
                "the answer's points are not {} for each asset",
                kinds.len()
            )));
        }
        let assets = points.len() / kinds.len();
        let (first, second) = if sum.is_some() {
            (doc.points("first", 1)?, doc.points("second", 1)?)
        } else {
            (Vec::new(), Vec::new())
        };
        if sum.is_some() && (first.len() != assets || second.len() != assets) {
            return Err(Error::Malformed(
                "the encrypted amounts are not one for each asset".into(),
            ));
        }
        Ok(Answer {
            offer: doc.id("offer")?,
            offer_digest: doc.digest("offer_digest")?,
            created: time(&doc, "created")?,
            facility: doc.optional_text("facility")?,
            kinds,
            reveal: read_flag(&doc, "reveal_matches")?,
            min_overlap: doc.bounded("min_overlap", 1, MAX_SET as u64)?,
            pad: doc.bounded("pad", 1, MAX_SET as u64)?,
            sum,
            commitment: doc.digest("commitment")?,
            blinded: doc.points("blinded", 1)?,
            points,
            first,
            second,
        })
    }
}

impl Receipt {
    /// The receipt's text up to its id: what the id is the digest of.
    fn body(&self) -> Object {
        let mut o = object("receipt");
        o.text("offer", &self.offer);
        o.text("offer_digest", &self.offer_digest);
        o.text("answer_digest", &self.answer_digest);
        o.text("starter_key", &hex(&self.starter_key));
        o.number("created", self.created);
        optional_text(&mut o, "borrower", self.borrower.as_ref());
        optional_text(&mut o, "starter_facility", self.starter_facility.as_ref());
        optional_text(&mut o, "answerer_facility", self.answerer_facility.as_ref());
        o.raw("kinds", &kinds_json(&self.kinds));
        o.number("threshold", self.threshold);
        o.flag("withheld", self.withheld);
        match self.count {
            Some(n) => o.number("count", n),
            None => o.null("count"),
        }
        let by_kind: Vec<String> = self
            .by_kind
            .iter()
            .map(|(k, v)| match v {
                Some(n) => format!("{}: {n}", quoted(k)),
                None => format!("{}: null", quoted(k)),
            })
            .collect();
        o.raw("by_kind", &format!("{{{}}}", by_kind.join(", ")));
        o.flag("reveal_matches", self.reveal);
        match self.starter_count {
            Some(n) => o.number("starter_count", n),
            None => o.null("starter_count"),
        }
        o.text("starter_commitment", &self.starter_commitment);
        o.text("answerer_commitment", &self.answerer_commitment);
        match &self.sum {
            Some((a, b)) => {
                o.points("first", std::slice::from_ref(a));
                o.points("second", std::slice::from_ref(b));
            }
            None => {
                o.null("first");
                o.null("second");
            }
        }
        o
    }

    /// The id the receipt's facts give: the SHA-256 of its body's text.
    pub fn digest(&self) -> String {
        sha256_hex(self.body().finish().as_bytes())
    }

    /// The receipt's facts with its id set from them, ready to be signed.
    pub fn sealed(mut self) -> Self {
        self.id = self.digest();
        self
    }

    pub fn to_text(&self) -> String {
        let mut o = self.body();
        o.text("id", &self.id);
        let signatures: Vec<String> = self
            .signatures
            .iter()
            .map(|s| {
                format!(
                    "{{\"role\": {}, \"public_key\": {}, \"signature\": {}}}",
                    quoted(&s.role),
                    quoted(&hex(&s.public)),
                    quoted(&hex(&s.signature))
                )
            })
            .collect();
        o.raw("signatures", &format!("[{}]", signatures.join(", ")));
        o.finish()
    }

    /// Reads a receipt's facts and signatures, and checks that they agree with each other and
    /// that the bytes are the receipt's own text, so that no two files read as one receipt. That
    /// the id matches the facts and the signatures the id is checked by
    /// [`super::protocol::verify`] and the answerer's finish, not here.
    ///
    /// # Errors
    ///
    /// [`Error::Malformed`] for a file that is not a receipt of this format, is inconsistent or is
    /// not written as this version writes it.
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        if bytes.len() as u64 > MAX_RECEIPT_BYTES {
            return Err(Error::TooLarge(format!(
                "a receipt is at most {MAX_RECEIPT_BYTES} bytes"
            )));
        }
        let doc = doc(bytes, "receipt")?;
        let withheld = read_flag(&doc, "withheld")?;
        let threshold = doc.bounded("threshold", 1, MAX_SET as u64)?;
        let count = read_optional_count(&doc, "count")?;
        if count.is_some_and(|c| c < threshold) {
            return Err(Error::Malformed(
                "the receipt shows a count below its own threshold".into(),
            ));
        }
        let kinds = read_kinds(&doc, "kinds")?;
        let by_kind = read_by_kind(&doc, &kinds, count, threshold)?;
        let sum = if doc.map.get("first").is_some_and(|v| !v.is_null()) {
            let a = doc.points("first", 1)?;
            let b = doc.points("second", 1)?;
            if a.len() != 1 || b.len() != 1 {
                return Err(Error::Malformed(
                    "a receipt carries one encrypted sum".into(),
                ));
            }
            Some((a[0], b[0]))
        } else {
            None
        };
        if withheld && (count.is_some() || sum.is_some() || !by_kind.is_empty()) {
            return Err(Error::Malformed(
                "a withheld receipt carries a result".into(),
            ));
        }
        if !withheld && count.is_none() {
            return Err(Error::Malformed("the receipt has no count".into()));
        }
        let reveal = read_flag(&doc, "reveal_matches")?;
        let starter_count = read_optional_count(&doc, "starter_count")?;
        if starter_count.is_some() && (!reveal || withheld) {
            return Err(Error::Malformed(
                "the receipt counts the starter's shared assets without the consent to".into(),
            ));
        }
        let Some(Value::Array(items)) = doc.map.get("signatures") else {
            return Err(Error::Malformed("\"signatures\" must be a list".into()));
        };
        if items.len() > 2 {
            return Err(Error::Malformed(
                "a receipt carries at most two signatures".into(),
            ));
        }
        let mut signatures = Vec::with_capacity(items.len());
        for item in items {
            let Value::Object(map) = item else {
                return Err(Error::Malformed("a signature must be an object".into()));
            };
            let inner = Doc { map: map.clone() };
            let role = inner.text("role")?;
            if role != "starter" && role != "answerer" {
                return Err(Error::Malformed(
                    "a signature's role is starter or answerer".into(),
                ));
            }
            if signatures.iter().any(|s: &Signature| s.role == role) {
                return Err(Error::Malformed(format!("the {role} signs twice")));
            }
            let public = unhex(inner.raw_text("public_key")?, 32, "a public key")?;
            let signature = unhex(inner.raw_text("signature")?, 64, "a signature")?;
            signatures.push(Signature {
                role: role.to_owned(),
                public: public
                    .try_into()
                    .map_err(|_| Error::Malformed("bad key".into()))?,
                signature: signature
                    .try_into()
                    .map_err(|_| Error::Malformed("bad signature".into()))?,
            });
        }
        let receipt = Receipt {
            offer: doc.id("offer")?,
            offer_digest: doc.digest("offer_digest")?,
            answer_digest: doc.digest("answer_digest")?,
            starter_key: key(&doc, "starter_key")?,
            created: time(&doc, "created")?,
            borrower: doc.optional_text("borrower")?,
            starter_facility: doc.optional_text("starter_facility")?,
            answerer_facility: doc.optional_text("answerer_facility")?,
            kinds,
            threshold,
            withheld,
            count,
            by_kind,
            reveal,
            starter_count,
            starter_commitment: doc.digest("starter_commitment")?,
            answerer_commitment: doc.digest("answerer_commitment")?,
            sum,
            id: doc.digest("id")?,
            signatures,
        };
        // A key repeated, a key this version does not write, other spacing or another order would
        // each give a file that reads as this receipt and is not its text.
        if receipt.to_text().as_bytes() != bytes {
            return Err(Error::Malformed(
                "the receipt is not written as a pledge receipt is: a field is repeated, unknown, \
                 moved or spaced otherwise"
                    .into(),
            ));
        }
        Ok(receipt)
    }
}

/// The counts by kind of key: one for every kind compared on, unless the receipt is withheld, each
/// at most the count and at least the threshold, or null when below it. Each shared asset shares
/// a key of at least one kind, so with every count shown they add up to at least the count.
fn read_by_kind(
    doc: &Doc,
    kinds: &[KeyKind],
    count: Option<u64>,
    threshold: u64,
) -> Result<BTreeMap<String, Option<u64>>, Error> {
    let Some(Value::Object(map)) = doc.map.get("by_kind") else {
        return Err(Error::Malformed("\"by_kind\" must be an object".into()));
    };
    let mut by_kind = BTreeMap::new();
    for (name, value) in map {
        let kind = KeyKind::parse(name)
            .filter(|k| kinds.contains(k))
            .ok_or_else(|| Error::Malformed("\"by_kind\" names a kind not compared on".into()))?;
        let n = match value {
            Value::Null => None,
            other => Some(other.as_u64().ok_or_else(|| {
                Error::Malformed("\"by_kind\" holds a count that is not a number".into())
            })?),
        };
        if let Some(n) = n {
            if count.is_none_or(|c| n > c) {
                return Err(Error::Malformed(
                    "\"by_kind\" counts more assets than the receipt shares".into(),
                ));
            }
            if n < threshold {
                return Err(Error::Malformed(
                    "\"by_kind\" shows a count below the threshold".into(),
                ));
            }
        }
        by_kind.insert(kind.name().to_owned(), n);
    }
    if let Some(count) = count {
        if by_kind.len() != kinds.len() {
            return Err(Error::Malformed(
                "\"by_kind\" does not count every kind compared on".into(),
            ));
        }
        let shown = by_kind
            .values()
            .try_fold(0u64, |total, n| n.map(|n| total.saturating_add(n)));
        if shown.is_some_and(|total| total < count) {
            return Err(Error::Malformed(
                "\"by_kind\" counts fewer assets than the receipt shares".into(),
            ));
        }
    }
    Ok(by_kind)
}

/// The base64 of a list of numbers, four bytes each, little-endian.
pub fn encode_u32s(values: &[u32]) -> String {
    let bytes: Vec<u8> = values.iter().flat_map(|v| v.to_le_bytes()).collect();
    base64::encode(&bytes)
}

/// The numbers [`encode_u32s`] wrote, at most `max` of them.
pub fn decode_u32s(text: &str, max: usize, what: &str) -> Result<Vec<u32>, Error> {
    let bytes = base64::decode(text, max.saturating_mul(4), what)?;
    let (chunks, rest) = bytes.as_chunks::<4>();
    if !rest.is_empty() {
        return Err(Error::Malformed(format!("{what} is not a list of numbers")));
    }
    Ok(chunks.iter().map(|c| u32::from_le_bytes(*c)).collect())
}

/// The base64 of a list of numbers, eight bytes each, little-endian.
pub fn encode_u64s(values: &[u64]) -> String {
    let bytes: Vec<u8> = values.iter().flat_map(|v| v.to_le_bytes()).collect();
    base64::encode(&bytes)
}

/// The numbers [`encode_u64s`] wrote, at most `max` of them.
pub fn decode_u64s(text: &str, max: usize, what: &str) -> Result<Vec<u64>, Error> {
    let bytes = base64::decode(text, max.saturating_mul(8), what)?;
    let (chunks, rest) = bytes.as_chunks::<8>();
    if !rest.is_empty() {
        return Err(Error::Malformed(format!("{what} is not a list of numbers")));
    }
    Ok(chunks.iter().map(|c| u64::from_le_bytes(*c)).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn offer() -> Offer {
        Offer {
            id: "00112233445566778899aabbccddeeff".into(),
            created: 1000,
            expires: 5000,
            borrower: Some("Borrower One".into()),
            facility: None,
            kinds: vec![KeyKind::Vin, KeyKind::Generic],
            sum: true,
            reveal: false,
            min_overlap: 1,
            pad: 100,
            commitment: "ab".repeat(32),
            starter_key: [9u8; 32],
            points: vec![[7u8; 32], [8u8; 32]],
        }
    }

    pub(crate) fn receipt() -> Receipt {
        Receipt {
            offer: "00".repeat(16),
            offer_digest: "11".repeat(32),
            answer_digest: "22".repeat(32),
            starter_key: [5u8; 32],
            created: 77,
            borrower: Some("Borrower One".into()),
            starter_facility: Some("Line A".into()),
            answerer_facility: None,
            kinds: vec![KeyKind::Vin],
            threshold: 1,
            withheld: false,
            count: Some(3),
            by_kind: BTreeMap::from([("vin".into(), Some(3))]),
            reveal: true,
            starter_count: Some(3),
            starter_commitment: "33".repeat(32),
            answerer_commitment: "44".repeat(32),
            sum: Some(([1u8; 32], [2u8; 32])),
            id: String::new(),
            signatures: vec![],
        }
        .sealed()
    }

    #[test]
    fn an_offer_round_trips() {
        let o = offer();
        assert_eq!(Offer::parse(o.to_text().as_bytes()).unwrap(), o);
    }

    #[test]
    fn a_receipt_round_trips_and_its_id_covers_every_fact() {
        let mut r = receipt();
        r.signatures.push(Signature {
            role: "starter".into(),
            public: [5u8; 32],
            signature: [6u8; 64],
        });
        let parsed = Receipt::parse(r.to_text().as_bytes()).unwrap();
        assert_eq!(parsed, r);
        assert_eq!(parsed.digest(), r.id);
        let mut changed = r.clone();
        changed.count = Some(4);
        assert_ne!(changed.digest(), r.id);
        changed = r.clone();
        changed.borrower = None;
        assert_ne!(changed.digest(), r.id);
    }

    #[test]
    fn an_inconsistent_receipt_is_refused() {
        let r = receipt();
        let text = r.to_text();
        let withheld = text.replace("\"withheld\": false", "\"withheld\": true");
        assert!(Receipt::parse(withheld.as_bytes()).is_err());
        let too_many = text.replace("{\"vin\": 3}", "{\"vin\": 9}");
        assert!(Receipt::parse(too_many.as_bytes()).is_err());
        let foreign = text.replace("{\"vin\": 3}", "{\"equipment\": 1}");
        assert!(Receipt::parse(foreign.as_bytes()).is_err());
        let handshake = text.replace("konstruct-pledge", "konstruct-handshake");
        assert!(Receipt::parse(handshake.as_bytes()).is_err());
    }

    #[test]
    fn a_receipt_not_in_its_own_canonical_form_is_refused() {
        let text = receipt().to_text();
        assert!(Receipt::parse(text.as_bytes()).is_ok());
        let spaced = text.replace("\"count\": 3", "\"count\":  3");
        assert!(matches!(
            Receipt::parse(spaced.as_bytes()),
            Err(Error::Malformed(_))
        ));
        let twice = text.replace("\"count\": 3,", "\"count\": 9,\n  \"count\": 3,");
        assert!(matches!(
            Receipt::parse(twice.as_bytes()),
            Err(Error::Malformed(_))
        ));
        let unknown = text.replace("\"count\": 3,", "\"count\": 3,\n  \"note\": \"x\",");
        assert!(matches!(
            Receipt::parse(unknown.as_bytes()),
            Err(Error::Malformed(_))
        ));
        let trailing = format!("{text}\n");
        assert!(matches!(
            Receipt::parse(trailing.as_bytes()),
            Err(Error::Malformed(_))
        ));
    }

    #[test]
    fn a_receipt_whose_counts_disagree_is_refused() {
        let text = receipt().to_text();
        // Below its own threshold, yet not withheld.
        let below = text.replace("\"threshold\": 1", "\"threshold\": 5");
        assert!(matches!(
            Receipt::parse(below.as_bytes()),
            Err(Error::Malformed(_))
        ));
        // Three shared assets, each sharing a key of some kind, yet two counted by kind.
        let fewer = text.replace("{\"vin\": 3}", "{\"vin\": 2}");
        assert!(matches!(
            Receipt::parse(fewer.as_bytes()),
            Err(Error::Malformed(_))
        ));
    }

    #[test]
    fn a_time_past_the_calendar_is_refused() {
        let mut o = offer();
        o.created = 1 << 60;
        o.expires = o.created + 10;
        assert!(matches!(
            Offer::parse(o.to_text().as_bytes()),
            Err(Error::Malformed(_))
        ));
        let mut r = receipt();
        r.created = u64::MAX;
        let r = r.sealed();
        assert!(matches!(
            Receipt::parse(r.to_text().as_bytes()),
            Err(Error::Malformed(_))
        ));
    }

    #[test]
    fn numbers_round_trip_through_base64() {
        let values = [0u32, 1, u32::MAX, 123_456];
        assert_eq!(decode_u32s(&encode_u32s(&values), 4, "x").unwrap(), values);
        assert!(decode_u32s(&encode_u32s(&values), 3, "x").is_err());
        let wide = [0u64, u64::MAX];
        assert_eq!(decode_u64s(&encode_u64s(&wide), 2, "x").unwrap(), wide);
    }
}

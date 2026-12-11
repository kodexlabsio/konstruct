//! The files a handshake sends and keeps: JSON with a `format_version`, the points of each list
//! as one base64 string, and every field checked as it is read.
//!
//! A file is read with a size cap and a depth cap, and a list is cut off at [`MAX_SET`] points,
//! before anything is computed from it. Text from the other side is shown in a terminal, so it is
//! limited in length and refused if it holds a control character.

use std::collections::BTreeMap;
use std::io::Read as _;
use std::path::Path;

use serde_json::{Map, Value};

use super::group::split;
use super::{Error, MAX_FILE_BYTES, MAX_SET, MAX_VALIDITY, base64, hex, unhex};

/// What every file says it is.
pub const FORMAT: &str = "konstruct-handshake";
/// The version of the files this reads and writes. It changes only when a file's meaning does.
pub const FORMAT_VERSION: u64 = 1;
const MAX_TEXT: usize = 128;
const MAX_DEFINITIONS: usize = 64;

/// The first offer's facts: what the starter asks and holds.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Offer {
    pub id: String,
    pub created: u64,
    pub expires: u64,
    pub entity: String,
    pub key: String,
    pub normaliser: String,
    /// The metric the starter asks the answerer to total over the overlap, by name.
    pub sum: Option<String>,
    pub min_overlap: u64,
    pub pad: u64,
    pub definitions: BTreeMap<String, String>,
    /// The starter's identifiers, blinded by its secret, shuffled and padded.
    pub points: Vec<[u8; 32]>,
}

/// The public key and unit of the encrypted values in an answer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SumPart {
    pub metric: String,
    pub scale: u32,
    pub public: [u8; 32],
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Answer {
    pub offer: String,
    pub offer_digest: String,
    pub created: u64,
    pub normaliser: String,
    pub min_overlap: u64,
    pub pad: u64,
    pub sum: Option<SumPart>,
    pub definitions: BTreeMap<String, String>,
    /// The offer's points blinded again, shuffled.
    pub blinded: Vec<[u8; 32]>,
    /// The answerer's identifiers, blinded by its secret, shuffled and padded.
    pub points: Vec<[u8; 32]>,
    /// With a sum, each of `points`' values encrypted: the first and second halves.
    pub first: Vec<[u8; 32]>,
    pub second: Vec<[u8; 32]>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Receipt {
    pub offer: String,
    pub answer_digest: String,
    pub created: u64,
    pub withheld: bool,
    pub count: Option<u64>,
    pub sum: Option<([u8; 32], [u8; 32])>,
}

/// The kind of a file, by its header, before the rest is read.
pub fn kind_of(bytes: &[u8]) -> Result<String, Error> {
    let doc = Doc::parse(bytes)?;
    Ok(doc.text("kind")?.to_owned())
}

/// The format characters (Unicode category Cf) that change how the text around them is shown or
/// hide that they are there: bidirectional marks, overrides and isolates, zero-width characters,
/// the soft hyphen, invisible operators, tags and the like, as ranges of code points.
const FORMAT_CHARACTERS: &[(u32, u32)] = &[
    (0x00ad, 0x00ad),
    (0x0600, 0x0605),
    (0x061c, 0x061c),
    (0x06dd, 0x06dd),
    (0x070f, 0x070f),
    (0x0890, 0x0891),
    (0x08e2, 0x08e2),
    (0x180e, 0x180e),
    (0x200b, 0x200f),
    (0x202a, 0x202e),
    (0x2060, 0x2064),
    (0x2066, 0x206f),
    (0xfeff, 0xfeff),
    (0xfff9, 0xfffb),
    (0x110bd, 0x110bd),
    (0x110cd, 0x110cd),
    (0x13430, 0x1343f),
    (0x1bca0, 0x1bca3),
    (0x1d173, 0x1d17a),
    (0xe0001, 0xe0001),
    (0xe0020, 0xe007f),
];

/// Whether text shows as it is written: no control character, no format character (Cf) and no
/// line or paragraph separator (Zl, Zp), any of which could reorder, hide or break what a terminal
/// or a page prints of a label another party chose.
pub(crate) fn shown_as_written(text: &str) -> bool {
    text.chars().all(|c| {
        let code = u32::from(c);
        !c.is_control()
            && code != 0x2028
            && code != 0x2029
            && !FORMAT_CHARACTERS
                .iter()
                .any(|&(low, high)| (low..=high).contains(&code))
    })
}

/// A file's bytes, refusing one past [`MAX_FILE_BYTES`] before reading it.
pub fn read_capped(path: &Path, cap: u64) -> Result<Vec<u8>, Error> {
    let io = |e: std::io::Error| Error::Io(format!("cannot read {}: {e}", path.display()));
    let file = std::fs::File::open(path).map_err(io)?;
    let meta = file.metadata().map_err(io)?;
    if !meta.is_file() {
        return Err(Error::Io(format!("{} is not a file", path.display())));
    }
    if meta.len() > cap {
        return Err(Error::TooLarge(format!(
            "{} is {} bytes; at most {cap} are read",
            path.display(),
            meta.len()
        )));
    }
    let mut bytes = Vec::with_capacity(usize::try_from(meta.len()).unwrap_or(0));
    // The file may grow after the check: read one byte past the cap and refuse it.
    file.take(cap + 1).read_to_end(&mut bytes).map_err(io)?;
    if bytes.len() as u64 > cap {
        return Err(Error::TooLarge(format!(
            "{} is larger than the {cap} bytes allowed",
            path.display()
        )));
    }
    Ok(bytes)
}

/// A file of a handshake, read with the cap that applies to every one.
pub fn read_file(path: &Path) -> Result<Vec<u8>, Error> {
    read_capped(path, MAX_FILE_BYTES)
}

// ---- writing ----

/// A JSON object written field by field, in a fixed order, so the same facts give the same text.
pub(crate) struct Object {
    pub(crate) out: String,
}

impl Object {
    fn new(kind: &str) -> Self {
        Object::new_as(FORMAT, FORMAT_VERSION, kind)
    }

    /// An object that begins with the format, the version and the kind of a file of `format`.
    pub(crate) fn new_as(format: &str, version: u64, kind: &str) -> Self {
        let mut o = Object {
            out: String::from("{\n"),
        };
        o.text("format", format);
        o.number("format_version", version);
        o.text("kind", kind);
        o
    }

    /// A field whose value is JSON text the caller wrote.
    pub(crate) fn raw(&mut self, name: &str, json: &str) {
        self.key(name);
        self.out.push_str(json);
    }

    pub(crate) fn key(&mut self, name: &str) {
        if !self.out.ends_with("{\n") {
            self.out.push_str(",\n");
        }
        self.out.push_str("  ");
        self.out.push_str(&quoted(name));
        self.out.push_str(": ");
    }

    pub(crate) fn text(&mut self, name: &str, value: &str) {
        self.key(name);
        self.out.push_str(&quoted(value));
    }

    pub(crate) fn number(&mut self, name: &str, value: u64) {
        self.key(name);
        self.out.push_str(&value.to_string());
    }

    pub(crate) fn flag(&mut self, name: &str, value: bool) {
        self.key(name);
        self.out.push_str(if value { "true" } else { "false" });
    }

    pub(crate) fn null(&mut self, name: &str) {
        self.key(name);
        self.out.push_str("null");
    }

    pub(crate) fn points(&mut self, name: &str, points: &[[u8; 32]]) {
        self.text(name, &base64::encode(points.as_flattened()));
    }

    pub(crate) fn map(&mut self, name: &str, map: &BTreeMap<String, String>) {
        self.key(name);
        self.out.push('{');
        for (i, (k, v)) in map.iter().enumerate() {
            if i > 0 {
                self.out.push_str(", ");
            }
            self.out.push_str(&quoted(k));
            self.out.push_str(": ");
            self.out.push_str(&quoted(v));
        }
        self.out.push('}');
    }

    pub(crate) fn finish(mut self) -> String {
        self.out.push_str("\n}\n");
        self.out
    }
}

pub(crate) fn quoted(text: &str) -> String {
    serde_json::to_string(text).unwrap_or_else(|_| "\"\"".into())
}

impl Offer {
    pub fn to_text(&self) -> String {
        let mut o = Object::new("offer");
        o.text("id", &self.id);
        o.number("created", self.created);
        o.number("expires", self.expires);
        o.text("entity", &self.entity);
        o.text("key", &self.key);
        o.text("normaliser", &self.normaliser);
        match &self.sum {
            Some(metric) => o.text("sum", metric),
            None => o.null("sum"),
        }
        o.number("min_overlap", self.min_overlap);
        o.number("pad", self.pad);
        o.map("definitions", &self.definitions);
        o.points("points", &self.points);
        o.finish()
    }

    /// # Errors
    ///
    /// [`Error::Malformed`], [`Error::TooLarge`] or [`Error::Expired`] for a file that is not an
    /// offer of this format, is inconsistent or is too large.
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        let doc = Doc::expect(bytes, "offer")?;
        let created = doc.number("created")?;
        let expires = doc.number("expires")?;
        if expires <= created || expires - created > MAX_VALIDITY {
            return Err(Error::Malformed(
                "the offer's validity is not between zero and 31 days".into(),
            ));
        }
        Ok(Offer {
            id: doc.id("id")?,
            created,
            expires,
            entity: doc.text("entity")?.to_owned(),
            key: doc.text("key")?.to_owned(),
            normaliser: doc.text("normaliser")?.to_owned(),
            sum: doc.optional_text("sum")?,
            min_overlap: doc.bounded("min_overlap", 1, MAX_SET as u64)?,
            pad: doc.bounded("pad", 1, MAX_SET as u64)?,
            definitions: doc.definitions()?,
            points: doc.points("points", 1)?,
        })
    }
}

impl Answer {
    pub fn to_text(&self) -> String {
        let mut o = Object::new("answer");
        o.text("offer", &self.offer);
        o.text("offer_digest", &self.offer_digest);
        o.number("created", self.created);
        o.text("normaliser", &self.normaliser);
        o.number("min_overlap", self.min_overlap);
        o.number("pad", self.pad);
        match &self.sum {
            Some(sum) => {
                o.key("sum");
                o.out.push_str(&format!(
                    "{{\"metric\": {}, \"scale\": {}, \"public\": {}}}",
                    quoted(&sum.metric),
                    sum.scale,
                    quoted(&hex(&sum.public))
                ));
            }
            None => o.null("sum"),
        }
        o.map("definitions", &self.definitions);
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
        let doc = Doc::expect(bytes, "answer")?;
        let sum = match doc.map.get("sum") {
            None | Some(Value::Null) => None,
            Some(Value::Object(inner)) => {
                let inner = Doc { map: inner.clone() };
                let public = unhex(inner.text("public")?, 32, "the public key")?;
                let scale = u32::try_from(inner.bounded("scale", 0, 12)?).unwrap_or(0);
                Some(SumPart {
                    metric: inner.text("metric")?.to_owned(),
                    scale,
                    public: public
                        .try_into()
                        .map_err(|_| Error::Malformed("bad key".into()))?,
                })
            }
            Some(_) => return Err(Error::Malformed("\"sum\" must be an object or null".into())),
        };
        let points = doc.points("points", 1)?;
        let (first, second) = if sum.is_some() {
            (doc.points("first", 1)?, doc.points("second", 1)?)
        } else {
            (Vec::new(), Vec::new())
        };
        if sum.is_some() && (first.len() != points.len() || second.len() != points.len()) {
            return Err(Error::Malformed(
                "the encrypted values are not as many as the identifiers".into(),
            ));
        }
        Ok(Answer {
            offer: doc.id("offer")?,
            offer_digest: doc.digest("offer_digest")?,
            created: doc.number("created")?,
            normaliser: doc.text("normaliser")?.to_owned(),
            min_overlap: doc.bounded("min_overlap", 1, MAX_SET as u64)?,
            pad: doc.bounded("pad", 1, MAX_SET as u64)?,
            sum,
            definitions: doc.definitions()?,
            blinded: doc.points("blinded", 1)?,
            points,
            first,
            second,
        })
    }
}

impl Receipt {
    pub fn to_text(&self) -> String {
        let mut o = Object::new("receipt");
        o.text("offer", &self.offer);
        o.text("answer_digest", &self.answer_digest);
        o.number("created", self.created);
        o.flag("withheld", self.withheld);
        match self.count {
            Some(n) => o.number("count", n),
            None => o.null("count"),
        }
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
        o.finish()
    }

    /// # Errors
    ///
    /// As [`Offer::parse`].
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        let doc = Doc::expect(bytes, "receipt")?;
        let withheld = match doc.map.get("withheld") {
            Some(Value::Bool(b)) => *b,
            _ => {
                return Err(Error::Malformed(
                    "\"withheld\" must be true or false".into(),
                ));
            }
        };
        let count = match doc.map.get("count") {
            None | Some(Value::Null) => None,
            Some(_) => Some(doc.number("count")?),
        };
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
        if withheld && (count.is_some() || sum.is_some()) {
            return Err(Error::Malformed(
                "a withheld receipt carries a result".into(),
            ));
        }
        if !withheld && count.is_none() {
            return Err(Error::Malformed("the receipt has no count".into()));
        }
        Ok(Receipt {
            offer: doc.id("offer")?,
            answer_digest: doc.digest("answer_digest")?,
            created: doc.number("created")?,
            withheld,
            count,
            sum,
        })
    }
}

/// Refuses a definition whose name is not lower-case words or whose digest is not a SHA-256.
pub fn check_definition(name: &str, digest: &str) -> Result<(), Error> {
    let valid_name = !name.is_empty()
        && name.len() <= 64
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"._-".contains(&b));
    if !valid_name || unhex(digest, 32, "a definition").is_err() {
        return Err(Error::Malformed(format!(
            "definition {name:?} is not valid"
        )));
    }
    Ok(())
}

// ---- reading ----

pub(crate) struct Doc {
    pub(crate) map: Map<String, Value>,
}

impl Doc {
    pub(crate) fn parse(bytes: &[u8]) -> Result<Self, Error> {
        Doc::parse_as(bytes, FORMAT, FORMAT_VERSION, "handshake")
    }

    /// A file of `format` at `version`; `what` names the file in a refusal (`handshake`, `pledge`).
    pub(crate) fn parse_as(
        bytes: &[u8],
        format: &str,
        version: u64,
        what: &str,
    ) -> Result<Self, Error> {
        let value: Value = serde_json::from_slice(bytes)
            .map_err(|e| Error::Malformed(format!("not a {what} file: {e}")))?;
        let Value::Object(map) = value else {
            return Err(Error::Malformed(format!(
                "not a {what} file: not an object"
            )));
        };
        let doc = Doc { map };
        if doc.text("format")? != format {
            return Err(Error::Malformed(format!("not a konstruct {what} file")));
        }
        let found = doc.number("format_version")?;
        if found != version {
            return Err(Error::Malformed(format!(
                "format version {found}; this Konstruct reads version {version}"
            )));
        }
        Ok(doc)
    }

    pub(crate) fn expect(bytes: &[u8], kind: &str) -> Result<Self, Error> {
        Doc::expect_as(bytes, FORMAT, FORMAT_VERSION, "handshake", kind)
    }

    /// A file of `format` that must be of `kind`.
    pub(crate) fn expect_as(
        bytes: &[u8],
        format: &str,
        version: u64,
        what: &str,
        kind: &str,
    ) -> Result<Self, Error> {
        let doc = Doc::parse_as(bytes, format, version, what)?;
        let found = doc.text("kind")?;
        if found != kind {
            let article = if kind.starts_with(['a', 'e', 'i', 'o', 'u']) {
                "an"
            } else {
                "a"
            };
            return Err(Error::Malformed(format!(
                "this is a {what} {found}, and {article} {kind} is needed here"
            )));
        }
        Ok(doc)
    }

    pub(crate) fn raw_text(&self, name: &str) -> Result<&str, Error> {
        match self.map.get(name) {
            Some(Value::String(s)) => Ok(s),
            _ => Err(Error::Malformed(format!(
                "\"{name}\" is missing or not text"
            ))),
        }
    }

    /// Text that may be shown in a terminal: short and free of control characters.
    pub(crate) fn text(&self, name: &str) -> Result<&str, Error> {
        let text = self.raw_text(name)?;
        if text.is_empty() || text.len() > MAX_TEXT || !shown_as_written(text) {
            return Err(Error::Malformed(format!(
                "\"{name}\" is empty, longer than {MAX_TEXT} bytes or holds control characters"
            )));
        }
        Ok(text)
    }

    pub(crate) fn optional_text(&self, name: &str) -> Result<Option<String>, Error> {
        match self.map.get(name) {
            None | Some(Value::Null) => Ok(None),
            Some(_) => Ok(Some(self.text(name)?.to_owned())),
        }
    }

    pub(crate) fn number(&self, name: &str) -> Result<u64, Error> {
        self.map
            .get(name)
            .and_then(Value::as_u64)
            .ok_or_else(|| Error::Malformed(format!("\"{name}\" is missing or not a whole number")))
    }

    pub(crate) fn bounded(&self, name: &str, min: u64, max: u64) -> Result<u64, Error> {
        let n = self.number(name)?;
        if n < min || n > max {
            return Err(Error::Malformed(format!(
                "\"{name}\" is {n}, outside {min} to {max}"
            )));
        }
        Ok(n)
    }

    pub(crate) fn id(&self, name: &str) -> Result<String, Error> {
        let text = self.raw_text(name)?;
        unhex(text, 16, name)?;
        Ok(text.to_owned())
    }

    pub(crate) fn digest(&self, name: &str) -> Result<String, Error> {
        let text = self.raw_text(name)?;
        unhex(text, 32, name)?;
        Ok(text.to_owned())
    }

    pub(crate) fn points(&self, name: &str, min: usize) -> Result<Vec<[u8; 32]>, Error> {
        let text = self.raw_text(name)?;
        let bytes = base64::decode(text, MAX_SET * 32, name)?;
        split(&bytes, name, min, MAX_SET)
    }

    /// The definitions: each a name and the SHA-256 of what it says.
    pub(crate) fn definitions(&self) -> Result<BTreeMap<String, String>, Error> {
        let mut out = BTreeMap::new();
        match self.map.get("definitions") {
            None | Some(Value::Null) => return Ok(out),
            Some(Value::Object(map)) => {
                if map.len() > MAX_DEFINITIONS {
                    return Err(Error::TooLarge(format!(
                        "more than {MAX_DEFINITIONS} definitions"
                    )));
                }
                for (name, value) in map {
                    let Value::String(digest) = value else {
                        return Err(Error::Malformed(format!("definition {name:?} is not text")));
                    };
                    check_definition(name, digest)?;
                    out.insert(name.clone(), digest.clone());
                }
            }
            Some(_) => return Err(Error::Malformed("\"definitions\" must be an object".into())),
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn offer() -> Offer {
        Offer {
            id: "00112233445566778899aabbccddeeff".into(),
            created: 1000,
            expires: 5000,
            entity: "customer".into(),
            key: "email".into(),
            normaliser: "email".into(),
            sum: Some("revenue".into()),
            min_overlap: 10,
            pad: 1000,
            definitions: BTreeMap::from([("entity.grain".into(), "ab".repeat(32))]),
            points: vec![[7u8; 32], [8u8; 32]],
        }
    }

    #[test]
    fn an_offer_round_trips() {
        let o = offer();
        assert_eq!(Offer::parse(o.to_text().as_bytes()).unwrap(), o);
        let none = Offer { sum: None, ..o };
        assert_eq!(Offer::parse(none.to_text().as_bytes()).unwrap(), none);
    }

    #[test]
    fn an_answer_and_a_receipt_round_trip() {
        let answer = Answer {
            offer: offer().id,
            offer_digest: "cd".repeat(32),
            created: 1500,
            normaliser: "email".into(),
            min_overlap: 20,
            pad: 100,
            sum: Some(SumPart {
                metric: "revenue".into(),
                scale: 2,
                public: [9u8; 32],
            }),
            definitions: BTreeMap::new(),
            blinded: vec![[1u8; 32], [2u8; 32]],
            points: vec![[3u8; 32]],
            first: vec![[4u8; 32]],
            second: vec![[5u8; 32]],
        };
        assert_eq!(Answer::parse(answer.to_text().as_bytes()).unwrap(), answer);
        let plain = Answer {
            sum: None,
            first: vec![],
            second: vec![],
            ..answer
        };
        assert_eq!(Answer::parse(plain.to_text().as_bytes()).unwrap(), plain);
        let receipt = Receipt {
            offer: offer().id,
            answer_digest: "ef".repeat(32),
            created: 2000,
            withheld: false,
            count: Some(12),
            sum: Some(([1u8; 32], [2u8; 32])),
        };
        assert_eq!(
            Receipt::parse(receipt.to_text().as_bytes()).unwrap(),
            receipt
        );
        let held = Receipt {
            withheld: true,
            count: None,
            sum: None,
            ..receipt
        };
        assert_eq!(Receipt::parse(held.to_text().as_bytes()).unwrap(), held);
    }

    fn edited(f: impl FnOnce(&mut Map<String, Value>)) -> Vec<u8> {
        let mut value: Value = serde_json::from_str(&offer().to_text()).unwrap();
        f(value.as_object_mut().unwrap());
        serde_json::to_vec(&value).unwrap()
    }

    #[test]
    fn hostile_offers_are_refused() {
        let cases: Vec<(&str, Vec<u8>)> = vec![
            ("not json", b"{".to_vec()),
            ("array", b"[]".to_vec()),
            ("empty", b"".to_vec()),
            (
                "format",
                edited(|m| {
                    m.insert("format".into(), "other".into());
                }),
            ),
            (
                "version",
                edited(|m| {
                    m.insert("format_version".into(), 2.into());
                }),
            ),
            (
                "kind",
                edited(|m| {
                    m.insert("kind".into(), "answer".into());
                }),
            ),
            (
                "id",
                edited(|m| {
                    m.insert("id".into(), "zz".into());
                }),
            ),
            (
                "negative",
                edited(|m| {
                    m.insert("created".into(), (-1).into());
                }),
            ),
            (
                "expiry",
                edited(|m| {
                    m.insert("expires".into(), 10.into());
                }),
            ),
            (
                "year",
                edited(|m| {
                    m.insert("expires".into(), (MAX_VALIDITY + 2000).into());
                }),
            ),
            (
                "pad",
                edited(|m| {
                    m.insert("pad".into(), 0.into());
                }),
            ),
            (
                "min",
                edited(|m| {
                    m.insert("min_overlap".into(), 0.into());
                }),
            ),
            (
                "control",
                edited(|m| {
                    m.insert("entity".into(), "a\u{1b}[31m".into());
                }),
            ),
            (
                "long",
                edited(|m| {
                    m.insert("entity".into(), "a".repeat(200).into());
                }),
            ),
            (
                "points type",
                edited(|m| {
                    m.insert("points".into(), 5.into());
                }),
            ),
            (
                "points base64",
                edited(|m| {
                    m.insert("points".into(), "@@@@".into());
                }),
            ),
            (
                "points length",
                edited(|m| {
                    m.insert("points".into(), base64::encode(&[1u8; 33]).into());
                }),
            ),
            (
                "no points",
                edited(|m| {
                    m.insert("points".into(), "".into());
                }),
            ),
            (
                "definition",
                edited(|m| {
                    m.insert("definitions".into(), serde_json::json!({"A B": "x"}));
                }),
            ),
            (
                "definition value",
                edited(|m| {
                    m.insert("definitions".into(), serde_json::json!({"a": 1}));
                }),
            ),
            (
                "missing",
                edited(|m| {
                    m.remove("entity");
                }),
            ),
        ];
        for (name, bytes) in cases {
            assert!(Offer::parse(&bytes).is_err(), "{name} was accepted");
        }
    }

    #[test]
    fn text_that_could_reorder_or_hide_what_a_terminal_shows_is_refused() {
        for bad in [
            "line\u{202e}A",
            "zero\u{200b}width",
            "mark\u{200e}",
            "isolate\u{2066}x",
            "bom\u{feff}",
            "tag\u{e0041}",
            "lines\u{2028}apart",
            "paras\u{2029}apart",
            "soft\u{ad}hyphen",
        ] {
            let text = edited(|m| {
                m.insert("entity".into(), bad.into());
            });
            assert!(
                matches!(Offer::parse(&text), Err(Error::Malformed(_))),
                "{bad:?} was read"
            );
        }
        let fine = edited(|m| {
            m.insert("entity".into(), "Kunde \u{e9}t\u{e9} \u{4e2d}".into());
        });
        assert!(Offer::parse(&fine).is_ok());
    }

    #[test]
    fn a_list_past_the_cap_is_refused_before_it_is_split() {
        let big = base64::encode(&vec![1u8; (MAX_SET + 1) * 32]);
        let bytes = edited(|m| {
            m.insert("points".into(), big.into());
        });
        assert!(matches!(Offer::parse(&bytes), Err(Error::TooLarge(_))));
    }

    #[test]
    fn a_receipt_that_contradicts_itself_is_refused() {
        let mut r = Receipt {
            offer: offer().id,
            answer_digest: "ef".repeat(32),
            created: 1,
            withheld: true,
            count: Some(3),
            sum: None,
        };
        assert!(Receipt::parse(r.to_text().as_bytes()).is_err());
        r.withheld = false;
        r.count = None;
        assert!(Receipt::parse(r.to_text().as_bytes()).is_err());
    }

    #[test]
    fn a_file_of_the_wrong_kind_is_named_with_the_right_article() {
        let bytes = Object::new("receipt").finish();
        for (kind, article) in [("offer", "an offer"), ("answer", "an answer")] {
            let Err(Error::Malformed(message)) = Doc::expect(bytes.as_bytes(), kind).map(|_| ())
            else {
                panic!("a receipt was taken for {kind}");
            };
            assert!(
                message.contains(&format!("and {article} is needed")),
                "{message}"
            );
        }
        let offer = Object::new("offer").finish();
        let Err(Error::Malformed(message)) = Doc::expect(offer.as_bytes(), "receipt").map(|_| ())
        else {
            panic!("an offer was taken for a receipt");
        };
        assert!(message.contains("and a receipt is needed"), "{message}");
    }

    #[test]
    fn kind_of_reads_the_header() {
        assert_eq!(kind_of(offer().to_text().as_bytes()).unwrap(), "offer");
        assert!(kind_of(b"{}").is_err());
    }

    #[test]
    fn a_file_past_the_cap_is_not_read() {
        let dir = std::env::temp_dir().join(format!("hs-wire-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("big");
        std::fs::write(&path, vec![b' '; 1000]).unwrap();
        assert!(matches!(read_capped(&path, 999), Err(Error::TooLarge(_))));
        assert_eq!(read_capped(&path, 1000).unwrap().len(), 1000);
        assert!(read_capped(&dir, 1000).is_err());
        assert!(read_capped(&dir.join("none"), 1000).is_err());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

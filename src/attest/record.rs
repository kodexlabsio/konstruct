//! The run record: one run's receipt as `konstruct ask`, `konstruct crew` or `konstruct agent`
//! wrote it, with secrets taken out, sealed with the kind of run and when it was issued, and the
//! measures a ledger computes from it.
//!
//! A record is one line of JSON:
//!
//! ```text
//! {"format": "konstruct-run", "format_version": 1, "kind": "ask", "issued": "2026-12-11T10:00:00.123456Z", "open": {...}, "sealed": "<sha256>", "run": {...}, "digest": "<sha256>"}
//! ```
//!
//! `run` is the receipt. `open` is what the measures are computed from and nothing more
//! ([`project`]): how the run ended, each number it stated with the reference it was written as,
//! the cells of the results those references read, the definitions of those results, the
//! digests of the numbers the answer guard refused and, for a crew, each claim's verdict. `sealed`
//! is the SHA-256 of the receipt's bytes. The digest covers every byte up to `sealed`, in the
//! domain `konstruct-run-v1`, and is the run's receipt in a ledger, so a sample can open a run's
//! measured part without its receipt: the rows no number cites, the SQL, the question and the
//! patch stay with the record. With the receipt, `open` must be exactly what [`project`] makes of
//! it.
//!
//! The digest is not a signature: whoever can write the file can write a new record with a
//! matching digest. What makes a record count is the ledger that signs it.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde_json::{Map, Value, json};

use super::json;
use super::time::is_moment;
use super::{Error, label};
use crate::guard::refs::{self, Expr, Format};
use crate::handshake::sha256_hex;
use crate::handshake::wire::quoted;

/// What a run record says it is.
pub const RUN_FORMAT: &str = "konstruct-run";
/// The version of the run record.
pub const RUN_VERSION: u64 = 1;
/// The domain a record's digest is made in.
pub const RUN_DOMAIN: &[u8] = b"konstruct-run-v1\0";
/// The kinds of run that write a record.
pub const KINDS: [&str; 3] = ["ask", "crew", "agent"];
/// The most numbers, claims, results or definitions one record's measures read of each.
pub const MAX_ITEMS: usize = 100_000;
/// The most definitions one run's measures keep.
pub const MAX_DEFINITIONS: usize = 1000;
/// The largest amount one number puts at stake, in cents: a larger one is counted as this much and
/// the run says how many were capped. With [`MAX_ITEMS`] numbers a run and a million runs a
/// ledger, no sum of them overflows.
pub const MAX_AMOUNT_CENTS: u128 = 1_000_000_000_000_000_000_000_000;

const RECORD_KEYS: [&str; 8] = [
    "format",
    "format_version",
    "kind",
    "issued",
    "open",
    "sealed",
    "run",
    "digest",
];

fn header(kind: &str, issued: &str) -> String {
    format!(
        "{{\"format\": \"{RUN_FORMAT}\", \"format_version\": {RUN_VERSION}, \"kind\": {}, \"issued\": {}, \"open\": ",
        quoted(kind),
        quoted(issued)
    )
}

/// The digest of a record of `kind` issued at `issued` whose measured part is `open` (its text as
/// written) and whose receipt's SHA-256 is `sealed`: the run's receipt in a ledger.
pub fn digest_of(kind: &str, issued: &str, open: &str, sealed: &str) -> String {
    let mut bytes = RUN_DOMAIN.to_vec();
    bytes.extend_from_slice(header(kind, issued).as_bytes());
    bytes.extend_from_slice(open.as_bytes());
    bytes.extend_from_slice(format!(", \"sealed\": \"{sealed}\", ").as_bytes());
    sha256_hex(&bytes)
}

/// `value` with every secret taken out of each text and each key, as the crew's redaction finds
/// them, so that what is written is always JSON whatever a secret held.
fn redacted(value: Value) -> Result<Value, Error> {
    let clean = |text: &str| -> Result<String, Error> {
        crate::crew::redact(text)
            .map(|(clean, _)| clean)
            .map_err(Error::Input)
    };
    Ok(match value {
        Value::String(text) => Value::String(clean(&text)?),
        Value::Array(items) => {
            Value::Array(items.into_iter().map(redacted).collect::<Result<_, _>>()?)
        }
        Value::Object(map) => {
            let mut out = Map::new();
            for (key, item) in map {
                out.insert(clean(&key)?, redacted(item)?);
            }
            Value::Object(out)
        }
        other => other,
    })
}

/// A record of a run of `kind` issued at `issued`, around `body`, the receipt's JSON, with every
/// secret in its text taken out first.
///
/// # Errors
///
/// [`Error::Input`] for an unknown kind, a time not written as a moment in UTC, or a body that is
/// not one JSON object; [`Error::Malformed`] for a receipt that does not have the fields of its
/// kind.
pub fn seal(kind: &str, issued: &str, body: &str) -> Result<String, Error> {
    if !KINDS.contains(&kind) {
        return Err(Error::Input(format!("{kind:?} is not a kind of run")));
    }
    if !is_moment(issued) {
        return Err(Error::Input(format!(
            "{issued:?} is not a moment in UTC as YYYY-MM-DDTHH:MM:SS.ffffffZ"
        )));
    }
    let Ok(value @ Value::Object(_)) = json::parse(body.as_bytes(), "the run") else {
        return Err(Error::Input("the run is not one JSON object".into()));
    };
    let run = serde_json::to_string(&redacted(value)?)
        .map_err(|e| Error::Input(format!("the run cannot be written: {e}")))?;
    // Projected from the text as written, as every reader reads it, so that the measured part is
    // the same function of the same bytes for the writer and every reader.
    let Value::Object(read) = json::parse(run.as_bytes(), "the run")? else {
        return Err(Error::Input("the run is not one JSON object".into()));
    };
    let open = project(kind, &read)?;
    let sealed = sha256_hex(run.as_bytes());
    let digest = digest_of(kind, issued, &open, &sealed);
    Ok(format!(
        "{}{open}, \"sealed\": \"{sealed}\", \"run\": {run}, \"digest\": \"{digest}\"}}\n",
        header(kind, issued)
    ))
}

/// A run record read and checked against its own digest.
#[derive(Debug, Clone)]
pub struct Record {
    pub kind: String,
    pub issued: String,
    /// The measured part, as read.
    pub open: Map<String, Value>,
    /// The measured part's text, as written.
    pub open_text: String,
    pub sealed: String,
    /// The record's digest: the run's receipt in a ledger.
    pub digest: String,
}

/// The digest at the end of `bytes`, if they end as a run record does, without reading the rest.
pub fn trailing_digest(bytes: &[u8]) -> Option<&str> {
    let tail = bytes.strip_suffix(b"\"}\n")?;
    let start = tail.len().checked_sub(64)?;
    let digest = std::str::from_utf8(&tail[start..]).ok()?;
    (tail[..start].ends_with(b"\"digest\": \"") && super::is_hex(digest, 32)).then_some(digest)
}

/// Reads a record and checks it: its keys, its header, its receipt against `sealed`, its measured
/// part against the receipt, and its digest against both.
///
/// # Errors
///
/// [`Error::Malformed`] for a file that is not a run record of this version, gives a key twice or
/// a key a record does not hold, whose measured part is not its receipt's, or whose digest does
/// not match its bytes.
pub fn open(bytes: &[u8]) -> Result<Record, Error> {
    let malformed = |m: &str| Error::Malformed(m.to_owned());
    let Value::Object(map) = json::parse(bytes, "the record")? else {
        return Err(malformed("not a run record: not a JSON object"));
    };
    if let Some(key) = map.keys().find(|k| !RECORD_KEYS.contains(&k.as_str())) {
        return Err(Error::Malformed(format!(
            "not a run record: it holds the key {:?}, which a record does not",
            key.chars().take(40).collect::<String>()
        )));
    }
    if map.get("format").and_then(Value::as_str) != Some(RUN_FORMAT) {
        return Err(malformed("not a Konstruct run record"));
    }
    if map.get("format_version").and_then(Value::as_u64) != Some(RUN_VERSION) {
        return Err(malformed(
            "a run record of a format version this Konstruct does not read",
        ));
    }
    let kind = map
        .get("kind")
        .and_then(Value::as_str)
        .filter(|k| KINDS.contains(k))
        .ok_or_else(|| malformed("the record names no kind of run Konstruct writes"))?;
    let issued = map
        .get("issued")
        .and_then(Value::as_str)
        .filter(|t| is_moment(t))
        .ok_or_else(|| malformed("the record's time of issue is not a moment in UTC"))?;
    let hex_field = |key: &str| {
        map.get(key)
            .and_then(Value::as_str)
            .filter(|d| super::is_hex(d, 32))
            .ok_or_else(|| {
                Error::Malformed(format!("the record's {key} is not 64 hexadecimal digits"))
            })
    };
    let digest = hex_field("digest")?;
    let sealed = hex_field("sealed")?;
    let Some(Value::Object(run)) = map.get("run") else {
        return Err(malformed("the record's run is not an object"));
    };
    // The bytes as written: the header exactly, the measured part, the seal, the receipt and the
    // digest. A string cannot hold the marker, whose quotes it would escape, so its first place
    // is where the measured part ends.
    let rewritten = || {
        malformed(
            "the record is not written as Konstruct writes one: it was rewritten after it was sealed",
        )
    };
    let start = header(kind, issued);
    let suffix = format!(", \"digest\": \"{digest}\"}}\n");
    let middle = bytes
        .strip_prefix(start.as_bytes())
        .and_then(|rest| rest.strip_suffix(suffix.as_bytes()))
        .ok_or_else(rewritten)?;
    let marker = format!(", \"sealed\": \"{sealed}\", \"run\": ");
    let at = middle
        .windows(marker.len())
        .position(|w| w == marker.as_bytes())
        .ok_or_else(rewritten)?;
    let open_text = std::str::from_utf8(&middle[..at]).map_err(|_| rewritten())?;
    let run_bytes = &middle[at + marker.len()..];
    if sha256_hex(run_bytes) != sealed {
        return Err(malformed(
            "the record's receipt is not the one it sealed: it was changed after Konstruct wrote it",
        ));
    }
    if digest_of(kind, issued, open_text, sealed) != digest {
        return Err(malformed(
            "the record's digest does not match what it holds: it was changed after Konstruct wrote it",
        ));
    }
    if project(kind, run)? != open_text {
        return Err(malformed(
            "the record's measured part is not what its receipt says: it was changed after Konstruct wrote it",
        ));
    }
    let Some(Value::Object(open)) = map.get("open") else {
        return Err(malformed("the record's measured part is not an object"));
    };
    Ok(Record {
        kind: kind.to_owned(),
        issued: issued.to_owned(),
        open: open.clone(),
        open_text: open_text.to_owned(),
        sealed: sealed.to_owned(),
        digest: digest.to_owned(),
    })
}

/// A record's measured part read without its receipt, as a sample holds it, and the digest it
/// gives with `kind`, `issued` and `sealed`.
///
/// # Errors
///
/// [`Error::Malformed`] for a measured part that is not one JSON object.
pub fn open_part(
    kind: &str,
    issued: &str,
    open_text: &str,
    sealed: &str,
) -> Result<(Map<String, Value>, String), Error> {
    let Value::Object(open) = json::parse(open_text.as_bytes(), "the run's measured part")? else {
        return Err(Error::Malformed(
            "the run's measured part is not an object".into(),
        ));
    };
    Ok((open, digest_of(kind, issued, open_text, sealed)))
}

/// A definition a run cited, with what pinned it then.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct Definition {
    pub name: String,
    /// The fact that pinned it (`term:<node id>`), when the receipt recorded one.
    pub fact: Option<String>,
    /// The digest of what it said and required then (hexadecimal SHA-256).
    pub digest: Option<String>,
}

/// What one run did with the numbers, computed from its record's measured part alone, never
/// estimated.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Run {
    pub issued: String,
    pub kind: String,
    /// How the run ended, as its receipt says: `verified`, `unverified`, `briefed`, `passed` ...
    pub status: String,
    /// The record's digest, in hexadecimal.
    pub receipt: String,
    /// Distinct numbers the run's answer or claims stated: each traced, or not, or refused.
    pub stated: u64,
    /// Of those, the numbers whose reference, evaluated again over the cells of the results it
    /// reads, gives the text the run showed.
    pub traced: u64,
    /// Distinct numbers the answer guard refused.
    pub refused: u64,
    /// Claims the Auditor passed.
    pub accepted: u64,
    /// Claims the Auditor struck.
    pub rejected: u64,
    /// The money at stake in cents: the sum of the absolute amounts the run stated in a currency.
    pub stake: u128,
    /// Amounts larger than [`MAX_AMOUNT_CENTS`], each counted as that much.
    pub capped: u64,
    pub definitions: Vec<Definition>,
}

impl Run {
    /// The totals a node of the tree carries for this run.
    pub fn totals(&self) -> [u64; 5] {
        [
            self.stated,
            self.traced,
            self.refused,
            self.accepted,
            self.rejected,
        ]
    }
}

fn malformed(kind: &str, what: &str) -> Error {
    Error::Malformed(format!("the {kind} receipt's {what}"))
}

fn list<'a>(map: &'a Map<String, Value>, key: &str, kind: &str) -> Result<&'a [Value], Error> {
    match map.get(key) {
        Some(Value::Array(items)) if items.len() <= MAX_ITEMS => Ok(items),
        Some(Value::Array(_)) => Err(Error::TooLarge(format!(
            "the {kind} receipt's {key} holds more than {MAX_ITEMS} items"
        ))),
        _ => Err(malformed(kind, &format!("{key} is missing or not a list"))),
    }
}

fn optional_list<'a>(
    map: &'a Map<String, Value>,
    key: &str,
    kind: &str,
) -> Result<&'a [Value], Error> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(&[]),
        Some(_) => list(map, key, kind),
    }
}

fn object<'a>(value: &'a Value, kind: &str, what: &str) -> Result<&'a Map<String, Value>, Error> {
    value
        .as_object()
        .ok_or_else(|| malformed(kind, &format!("{what} is not an object")))
}

fn text<'a>(map: &'a Map<String, Value>, key: &str, kind: &str) -> Result<&'a str, Error> {
    let found = map
        .get(key)
        .and_then(Value::as_str)
        .ok_or_else(|| malformed(kind, &format!("{key} is missing or not text")))?;
    if !label(found) {
        return Err(malformed(
            kind,
            &format!(
                "{key} is empty, longer than {} bytes, or holds a character that could hide or reorder text",
                super::MAX_LABEL
            ),
        ));
    }
    Ok(found)
}

/// Text that may be empty (a number as shown, a reference as written), no longer than a reference
/// may be.
fn plain_text<'a>(map: &'a Map<String, Value>, key: &str, kind: &str) -> Result<&'a str, Error> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(""),
        Some(Value::String(s)) if s.len() <= refs::MAX_SOURCE * 4 => Ok(s),
        Some(_) => Err(malformed(kind, &format!("{key} is not text, or too long"))),
    }
}

fn ids(map: &Map<String, Value>, key: &str, kind: &str) -> Result<Vec<String>, Error> {
    optional_list(map, key, kind)?
        .iter()
        .map(|id| {
            id.as_str()
                .filter(|id| label(id))
                .map(str::to_owned)
                .ok_or_else(|| {
                    malformed(kind, &format!("{key} names a result that is not a label"))
                })
        })
        .collect()
}

/// The values a reference names, each once.
fn keys_of(expr: &Expr, into: &mut BTreeSet<String>) {
    match expr {
        Expr::Key(key) => {
            into.insert(key.clone());
        }
        Expr::Neg(inner) | Expr::Abs(inner) => keys_of(inner, into),
        Expr::Binary(_, left, right) => {
            keys_of(left, into);
            keys_of(right, into);
        }
    }
}

/// What makes two numbers the same number: the expression they evaluate, and whether it is shown
/// as a percentage. The same quantity restated in another sentence, a briefing or to another
/// number of places is one number.
fn identity(reference: &str, shown: &str) -> String {
    match refs::parse(reference) {
        Ok(r) => format!(
            "{}|{}",
            refs::show(&r.expr),
            if matches!(r.format, Format::Percent(_)) {
                "percent"
            } else {
                "value"
            }
        ),
        Err(_) => format!("unread|{reference}|{shown}"),
    }
}

/// The number a crew's guard refusal marks: `[not verified: X] is not a number Konstruct ...`.
fn refused_in(reason: &str) -> Option<&str> {
    let rest = reason.strip_prefix("[not verified: ")?;
    let (number, after) = rest.split_once(']')?;
    after
        .starts_with(" is not a number Konstruct computed")
        .then_some(number)
}

/// The values of a result by the key a reference names them with, as the answer guard reads them:
/// `r1.revenue[2]` for row 2, `r1.revenue` when there is one row and `r1` when there is one value,
/// in lower case; only those in `wanted`, and a later one of the same key in place of an earlier.
fn values_of(
    id: &str,
    result: &Map<String, Value>,
    wanted: &BTreeSet<String>,
    kind: &str,
) -> Result<BTreeMap<String, Value>, Error> {
    let mut found: BTreeMap<String, Value> = BTreeMap::new();
    let keys: Vec<&str> = optional_list(result, "keys", kind)?
        .iter()
        .map(|k| k.as_str().unwrap_or(""))
        .collect();
    let rows = optional_list(result, "rows", kind)?;
    let whole = id.to_lowercase();
    if rows.len() == 1 && keys.len() == 1 && wanted.contains(&whole) {
        let first = rows[0].as_array().and_then(|cells| cells.first());
        if let Some(cell) = first.filter(|c| c.as_f64().is_some_and(f64::is_finite)) {
            found.insert(whole, cell.clone());
        }
    }
    for (index, row) in rows.iter().enumerate() {
        let Some(cells) = row.as_array() else {
            return Err(malformed(
                kind,
                &format!("result {id} has a row that is not a list"),
            ));
        };
        for (key, cell) in keys.iter().zip(cells) {
            if !cell.as_f64().is_some_and(f64::is_finite) {
                continue;
            }
            if rows.len() == 1 {
                let name = format!("{id}.{key}").to_lowercase();
                if wanted.contains(&name) {
                    found.insert(name, cell.clone());
                }
            }
            let name = format!("{id}.{key}[{}]", index + 1).to_lowercase();
            if wanted.contains(&name) {
                found.insert(name, cell.clone());
            }
        }
    }
    Ok(found)
}

fn definitions_of(result: &Map<String, Value>, kind: &str) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for item in optional_list(result, "definitions", kind)? {
        let d = object(item, kind, "definition")?;
        let name = text(d, "name", kind)?;
        let fact = match d.get("fact") {
            None | Some(Value::Null) => Value::Null,
            Some(_) => Value::String(text(d, "fact", kind)?.to_owned()),
        };
        let digest = match d.get("digest") {
            None | Some(Value::Null) => Value::Null,
            Some(Value::String(s)) if super::is_hex(s, 32) => Value::String(s.clone()),
            Some(_) => {
                return Err(malformed(
                    kind,
                    &format!("digest of {name:?} is not 64 hexadecimal digits"),
                ));
            }
        };
        let unit = d.get("unit").and_then(Value::as_str).unwrap_or("");
        let currency = d.get("currency").and_then(Value::as_str).unwrap_or("");
        let money = unit.eq_ignore_ascii_case("currency") || !currency.is_empty();
        out.push(json!({"name": name, "fact": fact, "digest": digest, "money": money}));
    }
    Ok(out)
}

/// The measured part of a receipt of `kind`, as the text a record holds: how the run ended; each
/// distinct number it stated (the reference it was written as, the text shown, the results it
/// reads); the cells of those results its references name, with each result's definitions and
/// whether one is an amount of money; the SHA-256 of each distinct number the answer guard
/// refused; and for a crew each distinct claim's verdict. Nothing else of the receipt: no row
/// that no number cites, no SQL, no question, no prose and no patch.
///
/// # Errors
///
/// [`Error::Malformed`] for a receipt that does not have the fields of its kind, or holds a label
/// that could hide or reorder text; [`Error::TooLarge`] past [`MAX_ITEMS`].
pub fn project(kind: &str, run: &Map<String, Value>) -> Result<String, Error> {
    let status = text(run, "status", kind)?;
    let mut results: BTreeMap<String, &Map<String, Value>> = BTreeMap::new();
    for item in list(run, "results", kind)? {
        let result = object(item, kind, "result")?;
        let id = text(result, "id", kind)?;
        if results.insert(id.to_owned(), result).is_some() {
            return Err(malformed(kind, &format!("result {id} is given twice")));
        }
    }
    let mut cited: BTreeSet<String> = BTreeSet::new();
    let mut numbers: Vec<Value> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    let mut wanted: BTreeSet<String> = BTreeSet::new();
    let mut refused: BTreeSet<String> = BTreeSet::new();
    let mut claims: Vec<Value> = Vec::new();
    let mut number = |item: &Value, cited: &mut BTreeSet<String>| -> Result<(), Error> {
        let n = object(item, kind, "number")?;
        let reference = plain_text(n, "reference", kind)?.trim();
        let shown = plain_text(n, "text", kind)?;
        let reads = ids(n, "results", kind)?;
        cited.extend(reads.iter().cloned());
        if !seen.insert(identity(reference, shown)) {
            return Ok(());
        }
        if let Ok(r) = refs::parse(reference) {
            keys_of(&r.expr, &mut wanted);
        }
        numbers.push(json!({"reference": reference, "text": shown, "results": reads}));
        Ok(())
    };
    match kind {
        "ask" => {
            for item in list(run, "numbers", kind)? {
                number(item, &mut cited)?;
            }
            for item in list(run, "refused", kind)? {
                let shown = match item {
                    Value::Object(r) => plain_text(r, "text", kind)?,
                    Value::String(s) => s.as_str(),
                    _ => return Err(malformed(kind, "refusal is neither an object nor text")),
                };
                refused.insert(sha256_hex(shown.trim().as_bytes()));
            }
            cited.extend(ids(run, "cited", kind)?);
        }
        "crew" => {
            // A claim is counted once, by its id, wherever it appears.
            let mut every: Vec<&Value> = Vec::new();
            for report in list(run, "reports", kind)? {
                every.extend(list(object(report, kind, "report")?, "claims", kind)?);
                if every.len() > MAX_ITEMS {
                    return Err(Error::TooLarge(format!(
                        "the crew receipt holds more than {MAX_ITEMS} claims"
                    )));
                }
            }
            every.extend(list(run, "briefing", kind)?);
            let mut ids_seen: HashSet<&str> = HashSet::new();
            for claim in every {
                let claim = object(claim, kind, "claim")?;
                let id = text(claim, "id", kind)?;
                if !ids_seen.insert(id) {
                    continue;
                }
                for item in list(claim, "numbers", kind)? {
                    number(item, &mut cited)?;
                }
                cited.extend(ids(claim, "results", kind)?);
                for reason in optional_list(claim, "reasons", kind)? {
                    if let Some(shown) = reason.as_str().and_then(refused_in) {
                        refused.insert(sha256_hex(shown.trim().as_bytes()));
                    }
                }
                let verdict = claim
                    .get("status")
                    .and_then(Value::as_str)
                    .filter(|s| matches!(*s, "passed" | "struck"))
                    .unwrap_or("other");
                claims.push(json!({"id": id, "status": verdict}));
            }
        }
        _ => cited.extend(results.keys().cloned()),
    }
    if numbers.len() > MAX_ITEMS {
        return Err(Error::TooLarge(format!(
            "the {kind} receipt states more than {MAX_ITEMS} numbers"
        )));
    }
    let mut opened = Vec::new();
    for id in &cited {
        let Some(result) = results.get(id) else {
            continue;
        };
        opened.push(json!({
            "id": id,
            "definitions": definitions_of(result, kind)?,
            "values": values_of(id, result, &wanted, kind)?,
        }));
    }
    let open = json!({
        "status": status,
        "results": opened,
        "numbers": numbers,
        "refused": refused.into_iter().collect::<Vec<_>>(),
        "claims": claims,
    });
    serde_json::to_string(&open).map_err(|e| Error::Malformed(e.to_string()))
}

#[derive(Default)]
struct Tally {
    stated: u64,
    traced: u64,
    refused: u64,
    accepted: u64,
    rejected: u64,
    stake: u128,
    capped: u64,
}

struct Opened {
    definitions: Vec<Definition>,
    money: bool,
    values: HashMap<String, f64>,
}

fn opened_result(item: &Value, kind: &str) -> Result<(String, Opened), Error> {
    let r = object(item, kind, "result")?;
    let id = text(r, "id", kind)?.to_owned();
    let mut definitions = Vec::new();
    let mut money = false;
    for d in list(r, "definitions", kind)? {
        let d = object(d, kind, "definition")?;
        let optional = |key: &str| -> Result<Option<String>, Error> {
            match d.get(key) {
                None | Some(Value::Null) => Ok(None),
                Some(_) => text(d, key, kind).map(|t| Some(t.to_owned())),
            }
        };
        let digest = optional("digest")?;
        if digest.as_deref().is_some_and(|d| !super::is_hex(d, 32)) {
            return Err(malformed(
                kind,
                "definition's digest is not 64 hexadecimal digits",
            ));
        }
        money |= d
            .get("money")
            .and_then(Value::as_bool)
            .ok_or_else(|| malformed(kind, "definition does not say whether it is money"))?;
        definitions.push(Definition {
            name: text(d, "name", kind)?.to_owned(),
            fact: optional("fact")?,
            digest,
        });
    }
    let given = r
        .get("values")
        .and_then(Value::as_object)
        .ok_or_else(|| malformed(kind, "result's values are not an object"))?;
    let mut values = HashMap::new();
    for (key, value) in given {
        let number = value
            .as_f64()
            .filter(|n| n.is_finite())
            .ok_or_else(|| malformed(kind, "result's value is not a finite number"))?;
        values.insert(key.clone(), number);
    }
    Ok((
        id,
        Opened {
            definitions,
            money,
            values,
        },
    ))
}

/// The amount at stake of a traced value, in cents, and whether it was capped.
fn cents(value: f64) -> (u128, bool) {
    let cents = (value.abs() * 100.0).round();
    #[allow(clippy::cast_precision_loss)]
    if cents >= MAX_AMOUNT_CENTS as f64 {
        return (MAX_AMOUNT_CENTS, true);
    }
    // Finite, not negative and below the cap, so the conversion keeps the cent it was rounded to.
    #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
    (cents as u128, false)
}

/// The measures of one run, computed from its record's measured part alone:
///
/// - each distinct number stated is traced when every result it reads is opened, its reference
///   evaluates over those results' cells, and that value written in the reference's format is the
///   text the run showed;
/// - each distinct number the guard refused is stated and refused;
/// - each distinct claim of a crew is passed or struck by the Auditor;
/// - the definitions are those of the results the run cited, each once;
/// - the stake is the sum of the absolute values of the traced numbers that read a result
///   following a definition in a currency, other than those written as a percentage (the
///   reference's format, as the guard parses it), each capped at [`MAX_AMOUNT_CENTS`].
///
/// # Errors
///
/// [`Error::Malformed`] for a measured part that does not have its fields, or holds a label that
/// could hide or reorder text; [`Error::TooLarge`] past [`MAX_ITEMS`].
pub fn measure(
    kind: &str,
    issued: &str,
    receipt: &str,
    open: &Map<String, Value>,
) -> Result<Run, Error> {
    let status = text(open, "status", kind)?.to_owned();
    let mut results: HashMap<String, Opened> = HashMap::new();
    for item in list(open, "results", kind)? {
        let (id, opened) = opened_result(item, kind)?;
        if results.insert(id.clone(), opened).is_some() {
            return Err(malformed(kind, &format!("result {id} is given twice")));
        }
    }
    let mut tally = Tally::default();
    let mut seen: HashSet<String> = HashSet::new();
    for item in list(open, "numbers", kind)? {
        let n = object(item, kind, "number")?;
        let reference = plain_text(n, "reference", kind)?;
        let shown = plain_text(n, "text", kind)?;
        let reads = ids(n, "results", kind)?;
        if !seen.insert(identity(reference, shown)) {
            continue;
        }
        tally.stated += 1;
        let Some(opened) = reads
            .iter()
            .map(|id| results.get(id))
            .collect::<Option<Vec<&Opened>>>()
            .filter(|o| !o.is_empty())
        else {
            continue;
        };
        let Ok(parsed) = refs::parse(reference) else {
            continue;
        };
        let lookup: HashMap<String, f64> = opened
            .iter()
            .flat_map(|o| o.values.iter().map(|(k, v)| (k.clone(), *v)))
            .collect();
        let Ok(value) = refs::evaluate(&parsed.expr, &lookup, &mut Vec::new()) else {
            continue;
        };
        if !value.is_finite() || refs::render(value, parsed.format) != shown {
            continue;
        }
        tally.traced += 1;
        if matches!(parsed.format, Format::Percent(_)) || !opened.iter().any(|o| o.money) {
            continue;
        }
        let (amount, capped) = cents(value);
        tally.capped += u64::from(capped);
        tally.stake = tally
            .stake
            .checked_add(amount)
            .ok_or_else(|| malformed(kind, "amounts are too large to weigh"))?;
    }
    let refused: HashSet<&str> = list(open, "refused", kind)?
        .iter()
        .map(|r| {
            r.as_str()
                .filter(|r| super::is_hex(r, 32))
                .ok_or_else(|| malformed(kind, "refusal is not 64 hexadecimal digits"))
        })
        .collect::<Result<_, _>>()?;
    tally.stated += refused.len() as u64;
    tally.refused += refused.len() as u64;
    let mut claims: HashSet<&str> = HashSet::new();
    for claim in list(open, "claims", kind)? {
        let claim = object(claim, kind, "claim")?;
        if !claims.insert(text(claim, "id", kind)?) {
            continue;
        }
        match claim.get("status").and_then(Value::as_str) {
            Some("passed") => tally.accepted += 1,
            Some("struck") => tally.rejected += 1,
            _ => {}
        }
    }
    let mut definitions: Vec<Definition> =
        results.into_values().flat_map(|o| o.definitions).collect();
    definitions.sort();
    definitions.dedup();
    if definitions.len() > MAX_DEFINITIONS {
        return Err(Error::TooLarge(format!(
            "the {kind} receipt cites more than {MAX_DEFINITIONS} definitions"
        )));
    }
    Ok(Run {
        issued: issued.to_owned(),
        kind: kind.to_owned(),
        status,
        receipt: receipt.to_owned(),
        stated: tally.stated,
        traced: tally.traced,
        refused: tally.refused,
        accepted: tally.accepted,
        rejected: tally.rejected,
        stake: tally.stake,
        capped: tally.capped,
        definitions,
    })
}

/// A record read whole and measured.
///
/// # Errors
///
/// As [`open`] and [`measure`].
pub fn measured(bytes: &[u8]) -> Result<Run, Error> {
    let record = open(bytes)?;
    measure(&record.kind, &record.issued, &record.digest, &record.open)
}

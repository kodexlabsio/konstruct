//! The ledger: a period's run records measured, committed to in a Merkle sum tree, and signed.
//!
//! The file is written field by field in a fixed order, and read back only if Konstruct would
//! write exactly those bytes for what it says, so no key is unknown, repeated or moved and no two
//! files read as one ledger. Its head (everything before `runs`) is what the signature covers,
//! through its SHA-256, the ledger's id: the period, how many record files were found, how many
//! fell outside the period, which were left out and why (one of a closed set of codes), the
//! totals and rates, the drift of the definitions the runs cited, and the root of the tree over
//! the runs. The runs follow, one per line, in the order of their time of issue and then their
//! receipt's digest; each line is a leaf.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;

use serde_json::{Map, Value};

use super::files::{self, Found, UNREAD};
use super::record::{self, Definition, KINDS, Run};
use super::time::{day_of, is_day, is_moment};
use super::tree::{Node, Tree};
use super::{
    Error, FORMAT, FORMAT_VERSION, SIGNING_DOMAIN, cents_of, cents_text, is_hex, json, label, rate,
};
use crate::handshake::group::Deadline;
use crate::handshake::wire::{Object, quoted};
use crate::handshake::{hex, sha256_hex, unhex};
use crate::proof::sign;
use crate::proof::tree::Hash;

/// A file read whole that is not a run record Konstruct wrote: not one, damaged, or changed since.
pub const MALFORMED: &str = "malformed";
/// A file holding the same record as another file found.
pub const DUPLICATE: &str = "duplicate";
/// A record of the period issued after the ledger was made, while its files were being read.
pub const LATE: &str = "late";
/// The codes of a file read whole and left out; each is checked against the file's bytes.
pub const READ: [&str; 3] = [MALFORMED, DUPLICATE, LATE];

/// A file found and left out of the ledger, and why.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Excluded {
    pub file: String,
    /// The SHA-256 of its bytes, when they were read.
    pub sha256: Option<String>,
    /// Why: one of [`UNREAD`] when it was not read, with no digest, or one of [`READ`] when it was.
    pub reason: String,
}

/// A definition a run cited whose digest now is not the one it had then.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Drifted {
    /// The run's position in the ledger.
    pub run: u64,
    pub definition: String,
    pub fact: String,
    pub then: String,
    /// Its digest now, or `None` when the definition is gone.
    pub now: Option<String>,
}

/// The period's totals.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Totals {
    pub runs: u64,
    pub ask: u64,
    pub crew: u64,
    pub agent: u64,
    pub stated: u64,
    pub traced: u64,
    pub refused: u64,
    pub accepted: u64,
    pub rejected: u64,
    pub stake: u128,
    /// Amounts each counted as the most one number may put at stake.
    pub capped: u64,
}

impl Totals {
    /// The totals of `runs`, computed from their measures.
    ///
    /// # Errors
    ///
    /// [`Error::Malformed`] when a total overflows.
    pub fn of(runs: &[Run]) -> Result<Totals, Error> {
        let overflow = || Error::Malformed("the totals are too large to add".into());
        let mut t = Totals::default();
        for run in runs {
            t.runs += 1;
            match run.kind.as_str() {
                "ask" => t.ask += 1,
                "crew" => t.crew += 1,
                _ => t.agent += 1,
            }
            for (total, value) in [
                (&mut t.stated, run.stated),
                (&mut t.traced, run.traced),
                (&mut t.refused, run.refused),
                (&mut t.accepted, run.accepted),
                (&mut t.rejected, run.rejected),
            ] {
                *total = total.checked_add(value).ok_or_else(overflow)?;
            }
            t.stake = t.stake.checked_add(run.stake).ok_or_else(overflow)?;
            t.capped = t.capped.checked_add(run.capped).ok_or_else(overflow)?;
        }
        Ok(t)
    }

    /// The measures a node of the tree carries.
    pub fn measures(&self) -> [u64; 5] {
        [
            self.stated,
            self.traced,
            self.refused,
            self.accepted,
            self.rejected,
        ]
    }

    /// The rates: the share of numbers traced, the share refused, and the share of judged claims
    /// struck, each with four decimal places, or `None` where nothing was stated or judged.
    pub fn rates(&self) -> [Option<String>; 3] {
        [
            rate(self.traced, self.stated),
            rate(self.refused, self.stated),
            rate(self.rejected, self.accepted.saturating_add(self.rejected)),
        ]
    }
}

/// What the signature covers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Head {
    pub created: String,
    pub from: String,
    pub to: String,
    /// Run record files found.
    pub found: u64,
    /// Records read whole whose time of issue falls outside the period.
    pub outside: u64,
    /// Records in the ledger.
    pub included: u64,
    pub excluded: Vec<Excluded>,
    pub totals: Totals,
    /// Whether the definitions' digests were compared with the project's when the ledger was made.
    pub drift_checked: bool,
    /// Definitions cited by a receipt that recorded no digest for them, which no drift can be told
    /// of.
    pub unpinned: u64,
    pub drift: Vec<Drifted>,
    pub leaves: u64,
    pub root: Hash,
}

/// The ledger's signer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Signed {
    pub public: [u8; 32],
    pub signature: [u8; 64],
}

/// A ledger.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Ledger {
    pub head: Head,
    pub runs: Vec<Run>,
    pub id: String,
    pub signed: Signed,
}

// ---- writing ----

fn optional(value: Option<&str>) -> String {
    value.map_or_else(|| "null".to_owned(), quoted)
}

fn list(items: &[String], indent: &str) -> String {
    if items.is_empty() {
        return "[]".to_owned();
    }
    let inner = format!("{indent}  ");
    format!(
        "[\n{inner}{}\n{indent}]",
        items.join(&format!(",\n{inner}"))
    )
}

/// A run as its line in the ledger: the text its leaf is the hash of.
pub fn run_line(run: &Run) -> String {
    let definitions: Vec<String> = run
        .definitions
        .iter()
        .map(|d| {
            format!(
                "{{\"name\": {}, \"fact\": {}, \"digest\": {}}}",
                quoted(&d.name),
                optional(d.fact.as_deref()),
                optional(d.digest.as_deref())
            )
        })
        .collect();
    format!(
        "{{\"issued\": {}, \"kind\": {}, \"status\": {}, \"receipt\": {}, \"stated\": {}, \"traced\": {}, \
         \"refused\": {}, \"accepted\": {}, \"rejected\": {}, \"stake\": {}, \"capped\": {}, \"definitions\": [{}]}}",
        quoted(&run.issued),
        quoted(&run.kind),
        quoted(&run.status),
        quoted(&run.receipt),
        run.stated,
        run.traced,
        run.refused,
        run.accepted,
        run.rejected,
        quoted(&cents_text(run.stake)),
        run.capped,
        definitions.join(", ")
    )
}

/// The leaf of a run.
pub fn leaf(run: &Run) -> Node {
    Node::leaf(&run_line(run), run.totals(), run.stake)
}

fn head_object(head: &Head) -> Object {
    let mut o = Object::new_as(FORMAT, FORMAT_VERSION, "ledger");
    o.text("created", &head.created);
    o.text("from", &head.from);
    o.text("to", &head.to);
    o.number("found", head.found);
    o.number("outside", head.outside);
    o.number("included", head.included);
    let excluded: Vec<String> = head
        .excluded
        .iter()
        .map(|e| {
            format!(
                "{{\"file\": {}, \"sha256\": {}, \"reason\": {}}}",
                quoted(&e.file),
                optional(e.sha256.as_deref()),
                quoted(&e.reason)
            )
        })
        .collect();
    o.raw("excluded", &list(&excluded, "  "));
    let t = &head.totals;
    o.raw(
        "totals",
        &format!(
            "{{\"runs\": {}, \"ask\": {}, \"crew\": {}, \"agent\": {}, \"stated\": {}, \"traced\": {}, \
             \"refused\": {}, \"accepted\": {}, \"rejected\": {}, \"stake\": {}, \"capped\": {}}}",
            t.runs,
            t.ask,
            t.crew,
            t.agent,
            t.stated,
            t.traced,
            t.refused,
            t.accepted,
            t.rejected,
            quoted(&cents_text(t.stake)),
            t.capped
        ),
    );
    let [traced, refused, rejected] = t.rates();
    o.raw(
        "rates",
        &format!(
            "{{\"traced\": {}, \"refused\": {}, \"rejected\": {}}}",
            optional(traced.as_deref()),
            optional(refused.as_deref()),
            optional(rejected.as_deref())
        ),
    );
    o.flag("drift_checked", head.drift_checked);
    o.number("unpinned", head.unpinned);
    let drift: Vec<String> = head
        .drift
        .iter()
        .map(|d| {
            format!(
                "{{\"run\": {}, \"definition\": {}, \"fact\": {}, \"then\": {}, \"now\": {}}}",
                d.run,
                quoted(&d.definition),
                quoted(&d.fact),
                quoted(&d.then),
                optional(d.now.as_deref())
            )
        })
        .collect();
    o.raw("drift", &list(&drift, "  "));
    o.number("leaves", head.leaves);
    o.text("root", &hex(&head.root));
    o
}

/// The head's text: what the id is the SHA-256 of.
pub fn head_text(head: &Head) -> String {
    head_object(head).finish()
}

/// The signer as the files write it.
pub fn signed_text(signed: &Signed) -> String {
    format!(
        "{{\"public_key\": {}, \"signature\": {}}}",
        quoted(&hex(&signed.public)),
        quoted(&hex(&signed.signature))
    )
}

impl Ledger {
    pub fn to_text(&self) -> String {
        let mut o = head_object(&self.head);
        let runs: Vec<String> = self.runs.iter().map(run_line).collect();
        o.raw("runs", &list(&runs, "  "));
        o.text("id", &self.id);
        o.raw("signature", &signed_text(&self.signed));
        o.finish()
    }
}

// ---- reading ----

pub(crate) struct Fields<'a> {
    pub(crate) map: &'a Map<String, Value>,
    pub(crate) what: &'a str,
}

impl<'a> Fields<'a> {
    fn bad(&self, name: &str, why: &str) -> Error {
        Error::Malformed(format!("the {}'s {name:?} {why}", self.what))
    }

    pub(crate) fn get(&self, name: &str) -> Result<&'a Value, Error> {
        self.map
            .get(name)
            .ok_or_else(|| self.bad(name, "is missing"))
    }

    pub(crate) fn raw_text(&self, name: &str) -> Result<&'a str, Error> {
        self.get(name)?
            .as_str()
            .ok_or_else(|| self.bad(name, "is not text"))
    }

    pub(crate) fn label(&self, name: &str) -> Result<String, Error> {
        let text = self.raw_text(name)?;
        if !label(text) {
            return Err(self.bad(
                name,
                "is empty, too long or holds a character that could hide or reorder text",
            ));
        }
        Ok(text.to_owned())
    }

    pub(crate) fn optional_label(&self, name: &str) -> Result<Option<String>, Error> {
        match self.get(name)? {
            Value::Null => Ok(None),
            _ => self.label(name).map(Some),
        }
    }

    pub(crate) fn hex32(&self, name: &str) -> Result<String, Error> {
        let text = self.raw_text(name)?;
        if !is_hex(text, 32) {
            return Err(self.bad(name, "is not 64 hexadecimal digits"));
        }
        Ok(text.to_owned())
    }

    pub(crate) fn optional_hex32(&self, name: &str) -> Result<Option<String>, Error> {
        match self.get(name)? {
            Value::Null => Ok(None),
            _ => self.hex32(name).map(Some),
        }
    }

    pub(crate) fn number(&self, name: &str) -> Result<u64, Error> {
        self.get(name)?
            .as_u64()
            .ok_or_else(|| self.bad(name, "is not a whole number"))
    }

    pub(crate) fn cents(&self, name: &str) -> Result<u128, Error> {
        cents_of(self.raw_text(name)?).ok_or_else(|| self.bad(name, "is not an amount as 0.00"))
    }

    pub(crate) fn flag(&self, name: &str) -> Result<bool, Error> {
        self.get(name)?
            .as_bool()
            .ok_or_else(|| self.bad(name, "is not true or false"))
    }

    pub(crate) fn moment(&self, name: &str) -> Result<String, Error> {
        let text = self.raw_text(name)?;
        if !is_moment(text) {
            return Err(self.bad(name, "is not a moment in UTC"));
        }
        Ok(text.to_owned())
    }

    pub(crate) fn day(&self, name: &str) -> Result<String, Error> {
        let text = self.raw_text(name)?;
        if !is_day(text) {
            return Err(self.bad(name, "is not a day as YYYY-MM-DD"));
        }
        Ok(text.to_owned())
    }

    pub(crate) fn items(&self, name: &str) -> Result<&'a [Value], Error> {
        self.get(name)?
            .as_array()
            .map(Vec::as_slice)
            .ok_or_else(|| self.bad(name, "is not a list"))
    }

    pub(crate) fn object(&self, name: &str) -> Result<Fields<'a>, Error> {
        let map = self
            .get(name)?
            .as_object()
            .ok_or_else(|| self.bad(name, "is not an object"))?;
        Ok(Fields {
            map,
            what: self.what,
        })
    }
}

pub(crate) fn fields<'a>(value: &'a Value, what: &'a str) -> Result<Fields<'a>, Error> {
    value
        .as_object()
        .map(|map| Fields { map, what })
        .ok_or_else(|| Error::Malformed(format!("a {what} is not an object")))
}

/// A run read from its line.
pub(crate) fn read_run(value: &Value) -> Result<Run, Error> {
    let f = fields(value, "run")?;
    let kind = f.label("kind")?;
    if !KINDS.contains(&kind.as_str()) {
        return Err(Error::Malformed(format!(
            "a run of the unknown kind {kind:?}"
        )));
    }
    let mut definitions = Vec::new();
    for item in f.items("definitions")? {
        let d = fields(item, "definition")?;
        definitions.push(Definition {
            name: d.label("name")?,
            fact: d.optional_label("fact")?,
            digest: d.optional_hex32("digest")?,
        });
    }
    Ok(Run {
        issued: f.moment("issued")?,
        kind,
        status: f.label("status")?,
        receipt: f.hex32("receipt")?,
        stated: f.number("stated")?,
        traced: f.number("traced")?,
        refused: f.number("refused")?,
        accepted: f.number("accepted")?,
        rejected: f.number("rejected")?,
        stake: f.cents("stake")?,
        capped: f.number("capped")?,
        definitions,
    })
}

pub(crate) fn read_signed(f: &Fields<'_>) -> Result<Signed, Error> {
    let s = f.object("signature")?;
    let public = unhex(s.raw_text("public_key")?, 32, "the public key")?;
    let signature = unhex(s.raw_text("signature")?, 64, "the signature")?;
    Ok(Signed {
        public: public.try_into().expect("32 bytes"),
        signature: signature.try_into().expect("64 bytes"),
    })
}

fn header(f: &Fields<'_>, kind: &str) -> Result<(), Error> {
    if f.raw_text("format")? != FORMAT {
        return Err(Error::Malformed(format!("not a Konstruct attest {kind}")));
    }
    let version = f.number("format_version")?;
    if version != FORMAT_VERSION {
        return Err(Error::Malformed(format!(
            "format version {version}; this Konstruct reads version {FORMAT_VERSION}"
        )));
    }
    let found = f.raw_text("kind")?;
    if found != kind {
        return Err(Error::Malformed(format!(
            "this is an attest {}, and a {kind} is needed here",
            found.chars().take(40).collect::<String>()
        )));
    }
    Ok(())
}

pub(crate) fn read_head(f: &Fields<'_>) -> Result<Head, Error> {
    header(f, "ledger")?;
    let mut excluded = Vec::new();
    for item in f.items("excluded")? {
        let e = fields(item, "file left out")?;
        let reason = e.raw_text("reason")?;
        let sha256 = e.optional_hex32("sha256")?;
        let known = if sha256.is_some() {
            READ.contains(&reason)
        } else {
            UNREAD.contains(&reason)
        };
        if !known {
            return Err(Error::Malformed(format!(
                "a file left out gives the reason {:?}, which is not one a ledger gives for a file \
                 {} read",
                reason.chars().take(40).collect::<String>(),
                if sha256.is_some() {
                    "that was"
                } else {
                    "that was not"
                }
            )));
        }
        excluded.push(Excluded {
            file: e.label("file")?,
            sha256,
            reason: reason.to_owned(),
        });
    }
    let t = f.object("totals")?;
    let totals = Totals {
        runs: t.number("runs")?,
        ask: t.number("ask")?,
        crew: t.number("crew")?,
        agent: t.number("agent")?,
        stated: t.number("stated")?,
        traced: t.number("traced")?,
        refused: t.number("refused")?,
        accepted: t.number("accepted")?,
        rejected: t.number("rejected")?,
        stake: t.cents("stake")?,
        capped: t.number("capped")?,
    };
    let mut drift = Vec::new();
    for item in f.items("drift")? {
        let d = fields(item, "drift")?;
        drift.push(Drifted {
            run: d.number("run")?,
            definition: d.label("definition")?,
            fact: d.label("fact")?,
            then: d.hex32("then")?,
            now: d.optional_hex32("now")?,
        });
    }
    let root = unhex(f.raw_text("root")?, 32, "the root")?;
    Ok(Head {
        created: f.moment("created")?,
        from: f.day("from")?,
        to: f.day("to")?,
        found: f.number("found")?,
        outside: f.number("outside")?,
        included: f.number("included")?,
        excluded,
        totals,
        drift_checked: f.flag("drift_checked")?,
        unpinned: f.number("unpinned")?,
        drift,
        leaves: f.number("leaves")?,
        root: root.try_into().expect("32 bytes"),
    })
}

/// Reads a ledger, and refuses one that is not written exactly as Konstruct writes one.
///
/// # Errors
///
/// [`Error::Malformed`] for a file that is not a ledger of this version, gives a key twice, holds
/// a key a ledger does not, or is not in the form Konstruct writes.
pub fn parse(bytes: &[u8]) -> Result<Ledger, Error> {
    let value = json::parse(bytes, "the ledger")?;
    let f = fields(&value, "ledger")?;
    let head = read_head(&f)?;
    let runs = f
        .items("runs")?
        .iter()
        .map(read_run)
        .collect::<Result<Vec<_>, _>>()?;
    let ledger = Ledger {
        head,
        runs,
        id: f.hex32("id")?,
        signed: read_signed(&f)?,
    };
    if ledger.to_text().as_bytes() != bytes {
        return Err(Error::Malformed(
            "the ledger is not written as Konstruct writes one: a key is unknown, moved or \
             repeated, or the spacing was changed"
                .into(),
        ));
    }
    Ok(ledger)
}

/// Reads a ledger's head from its text, refusing any other form.
///
/// # Errors
///
/// As [`parse`].
pub fn parse_head(text: &str) -> Result<Head, Error> {
    let value = json::parse(text.as_bytes(), "the ledger's head")?;
    let head = read_head(&fields(&value, "ledger")?)?;
    if head_text(&head) != text {
        return Err(Error::Malformed(
            "the ledger's head is not written as Konstruct writes one".into(),
        ));
    }
    Ok(head)
}

// ---- building ----

/// The runs of a period, read from the files found one at a time, and the files left out.
pub struct Reader {
    from: String,
    to: String,
    created: String,
    seen: HashSet<String>,
    pub runs: Vec<Run>,
    pub excluded: Vec<Excluded>,
    pub outside: u64,
    pub found: u64,
}

fn in_period(run: &Run, from: &str, to: &str) -> bool {
    day_of(&run.issued) >= from && day_of(&run.issued) <= to
}

impl Reader {
    pub fn new(from: &str, to: &str, created: &str) -> Reader {
        Reader {
            from: from.to_owned(),
            to: to.to_owned(),
            created: created.to_owned(),
            seen: HashSet::new(),
            runs: Vec::new(),
            excluded: Vec::new(),
            outside: 0,
            found: 0,
        }
    }

    /// One file found: a record is opened, checked against its digest and measured; one that is
    /// not read, not a record, a copy of another or issued after the ledger was made is left out
    /// with its code, and one issued outside the period is counted.
    pub fn add(&mut self, file: Found) {
        self.found += 1;
        let bytes = match file.bytes {
            Ok(bytes) => bytes,
            Err(code) => {
                self.excluded.push(Excluded {
                    file: file.name,
                    sha256: None,
                    reason: code.to_owned(),
                });
                return;
            }
        };
        let mut exclude = |reason: &str| {
            self.excluded.push(Excluded {
                file: file.name.clone(),
                sha256: Some(sha256_hex(&bytes)),
                reason: reason.to_owned(),
            });
        };
        match record::measured(&bytes) {
            Err(_) => exclude(MALFORMED),
            Ok(run) if !self.seen.insert(run.receipt.clone()) => exclude(DUPLICATE),
            Ok(run) if !in_period(&run, &self.from, &self.to) => self.outside += 1,
            Ok(run) if run.issued > self.created => exclude(LATE),
            Ok(run) => self.runs.push(run),
        }
    }

    fn finish(mut self) -> (Vec<Run>, Vec<Excluded>, u64, u64) {
        self.runs.sort_by(|a, b| {
            (a.issued.as_str(), a.receipt.as_str()).cmp(&(b.issued.as_str(), b.receipt.as_str()))
        });
        (self.runs, self.excluded, self.outside, self.found)
    }
}

/// The definitions the runs cited whose digest is not the one `now` gives (absent: removed), and
/// how many were cited without a digest to compare.
pub fn drift(runs: &[Run], now: &HashMap<String, String>) -> (Vec<Drifted>, u64) {
    let mut drifted = Vec::new();
    let mut unpinned = 0;
    for (index, run) in runs.iter().enumerate() {
        for definition in &run.definitions {
            let (Some(fact), Some(then)) = (&definition.fact, &definition.digest) else {
                unpinned += 1;
                continue;
            };
            let current = now.get(fact);
            if current != Some(then) {
                drifted.push(Drifted {
                    run: index as u64,
                    definition: definition.name.clone(),
                    fact: fact.clone(),
                    then: then.clone(),
                    now: current.cloned(),
                });
            }
        }
    }
    (drifted, unpinned)
}

/// The head and runs of the ledger of `from` to `to` over the run records in `paths`, made at
/// `created` (taken before the files are read), not yet signed.
///
/// # Errors
///
/// [`Error::Input`] for a period or a time that cannot be read, or a ledger made before its period
/// begins; as [`files::gather`] for the files.
pub fn assemble(
    paths: &[PathBuf],
    deadline: &Deadline,
    from: &str,
    to: &str,
    created: &str,
    now: Option<&HashMap<String, String>>,
) -> Result<(Head, Vec<Run>), Error> {
    if !is_day(from) || !is_day(to) {
        return Err(Error::Input(
            "a period's first and last days are written YYYY-MM-DD".into(),
        ));
    }
    if from > to {
        return Err(Error::Input(format!(
            "the period begins on {from}, after it ends on {to}"
        )));
    }
    if !is_moment(created) {
        return Err(Error::Input(
            "the time of creation is not a moment in UTC".into(),
        ));
    }
    if day_of(created) < from {
        return Err(Error::Input(format!(
            "the period begins on {from}, after the ledger is made: no run of it can be in it yet"
        )));
    }
    let mut reader = Reader::new(from, to, created);
    files::gather(paths, deadline, |found| {
        reader.add(found);
        Ok(())
    })?;
    let (runs, excluded, outside, found) = reader.finish();
    let tree = Tree::new(runs.iter().map(leaf).collect())?;
    let totals = Totals::of(&runs)?;
    let (drift, unpinned) = drift(&runs, now.unwrap_or(&HashMap::new()));
    let head = Head {
        created: created.to_owned(),
        from: from.to_owned(),
        to: to.to_owned(),
        found,
        outside,
        included: runs.len() as u64,
        excluded,
        totals,
        drift_checked: now.is_some(),
        unpinned,
        drift: if now.is_some() { drift } else { Vec::new() },
        leaves: tree.leaves() as u64,
        root: tree.sealed(),
    };
    Ok((head, runs))
}

/// The ledger of `head` and `runs`, signed with the ed25519 key whose seed is `seed`.
///
/// # Errors
///
/// [`Error::Input`] for a key that is not 32 bytes.
pub fn sign(head: Head, runs: Vec<Run>, seed: &[u8]) -> Result<Ledger, Error> {
    let id = sha256_hex(head_text(&head).as_bytes());
    let (public, signature) = sign::sign_in(SIGNING_DOMAIN, seed, id.as_bytes())
        .map_err(|e| Error::Input(e.to_string()))?;
    Ok(Ledger {
        head,
        runs,
        id,
        signed: Signed { public, signature },
    })
}

// ---- verifying ----

/// One check of a verification.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Check {
    pub name: &'static str,
    pub ok: bool,
    pub message: String,
}

impl Check {
    pub fn new(name: &'static str, ok: bool, message: impl Into<String>) -> Check {
        Check {
            name,
            ok,
            message: message.into(),
        }
    }
}

/// The checks of a head's id and signature, and of the signer against a pinned key.
pub fn signature_checks(
    head: &Head,
    id: &str,
    signed: &Signed,
    pinned: Option<&[u8; 32]>,
) -> Vec<Check> {
    let mut checks = Vec::new();
    let computed = sha256_hex(head_text(head).as_bytes());
    checks.push(if computed == id {
        Check::new("id", true, "the id is the SHA-256 of the head")
    } else {
        Check::new(
            "id",
            false,
            "the id is not the SHA-256 of the head: the head was changed after it was signed",
        )
    });
    let verified = sign::verify_in(
        SIGNING_DOMAIN,
        &signed.public,
        id.as_bytes(),
        &signed.signature,
    );
    checks.push(match verified {
        Ok(()) => Check::new(
            "signature",
            true,
            "the signature is the key's, over the id, in the domain of attest ledgers",
        ),
        Err(_) => Check::new(
            "signature",
            false,
            "the signature is not the key's signature of the id",
        ),
    });
    if let Some(pinned) = pinned {
        checks.push(if pinned == &signed.public {
            Check::new("signer", true, "signed by the key pinned")
        } else {
            Check::new("signer", false, "signed by another key than the one pinned")
        });
    }
    checks
}

/// The checks that the runs are the ones the head counts, in order, within the period, and that
/// the totals, rates and root are theirs.
pub fn structure_checks(ledger: &Ledger) -> Vec<Check> {
    let head = &ledger.head;
    let runs = &ledger.runs;
    let mut checks = Vec::new();
    let counted = head
        .outside
        .checked_add(head.included)
        .and_then(|n| n.checked_add(head.excluded.len() as u64));
    let in_order = runs.windows(2).all(|pair| {
        (pair[0].issued.as_str(), pair[0].receipt.as_str())
            < (pair[1].issued.as_str(), pair[1].receipt.as_str())
    });
    let in_period = runs
        .iter()
        .all(|r| day_of(&r.issued) >= head.from.as_str() && day_of(&r.issued) <= head.to.as_str());
    let message;
    let ok = if counted != Some(head.found) {
        message = format!(
            "{} files found, but {} outside the period, {} included and {} left out",
            head.found,
            head.outside,
            head.included,
            head.excluded.len()
        );
        false
    } else if head.included != runs.len() as u64 || head.leaves != runs.len() as u64 {
        message = format!(
            "the head counts {} runs and {} leaves, and the ledger holds {}",
            head.included,
            head.leaves,
            runs.len()
        );
        false
    } else if !in_order {
        message = "the runs are not in the order of their time of issue and receipt, or one is \
                   given twice"
            .to_owned();
        false
    } else if !in_period {
        message = format!("a run was issued outside {} to {}", head.from, head.to);
        false
    } else {
        message = format!(
            "{} files found: {} runs included, {} outside the period, {} left out",
            head.found,
            head.included,
            head.outside,
            head.excluded.len()
        );
        true
    };
    checks.push(Check::new("count", ok, message));
    checks.push(match Totals::of(runs) {
        Ok(totals) if totals == head.totals => Check::new(
            "totals",
            true,
            "the totals and rates are the sums of the runs' measures",
        ),
        Ok(_) => Check::new(
            "totals",
            false,
            "the totals are not the sums of the runs' measures",
        ),
        Err(e) => Check::new("totals", false, e.to_string()),
    });
    checks.push(match Tree::new(runs.iter().map(leaf).collect()) {
        Ok(tree) => {
            let holds = tree.sealed() == head.root
                && tree.root().is_none_or(|root| {
                    root.totals == head.totals.measures() && root.mass == head.totals.stake
                });
            if holds {
                Check::new(
                    "root",
                    true,
                    "the root is the tree's over the runs, with the totals at its top",
                )
            } else {
                Check::new(
                    "root",
                    false,
                    "the root is not the tree's over the runs: a run was changed, removed, added or moved",
                )
            }
        }
        Err(e) => Check::new("root", false, e.to_string()),
    });
    let early = runs.iter().filter(|r| r.issued > head.created).count();
    checks.push(if day_of(&head.created) < head.from.as_str() {
        Check::new(
            "created",
            false,
            format!(
                "the ledger was made on {}, before its period begins on {}",
                day_of(&head.created),
                head.from
            ),
        )
    } else if early > 0 {
        Check::new(
            "created",
            false,
            format!(
                "{early} runs were issued after the ledger says it was made ({})",
                head.created
            ),
        )
    } else {
        Check::new(
            "created",
            true,
            "every run was issued before the ledger was made, within its period",
        )
    });
    checks.push(match drift_problem(head, runs) {
        None => Check::new(
            "drift",
            true,
            "the definitions cited without a digest are counted, and each drift names a \
             definition its run cited with that digest then",
        ),
        Some(why) => Check::new("drift", false, why),
    });
    checks
}

/// Why the head's drift and count of definitions cited without a digest are not the runs', if
/// they are not. What each definition is now is the project's, which [`drift`] compares again.
fn drift_problem(head: &Head, runs: &[Run]) -> Option<String> {
    let unpinned = runs
        .iter()
        .flat_map(|r| &r.definitions)
        .filter(|d| d.fact.is_none() || d.digest.is_none())
        .count() as u64;
    if unpinned != head.unpinned {
        return Some(format!(
            "the head counts {} definitions cited without a digest, and the runs cite {unpinned}",
            head.unpinned
        ));
    }
    if !head.drift_checked && !head.drift.is_empty() {
        return Some("the head reports drift though it says drift was not checked".into());
    }
    let key = |d: &Drifted| (d.run, d.definition.clone(), d.fact.clone(), d.then.clone());
    if !head.drift.windows(2).all(|w| key(&w[0]) < key(&w[1])) {
        return Some(
            "the drift is not in the order of the runs, or an entry is given twice".into(),
        );
    }
    for d in &head.drift {
        let cited = usize::try_from(d.run)
            .ok()
            .and_then(|at| runs.get(at))
            .is_some_and(|run| {
                run.definitions.iter().any(|c| {
                    c.name == d.definition
                        && c.fact.as_deref() == Some(d.fact.as_str())
                        && c.digest.as_deref() == Some(d.then.as_str())
                })
            });
        if !cited {
            return Some(format!(
                "run {} did not cite {:?} with the digest the drift gives for then",
                d.run, d.definition
            ));
        }
        if d.now.as_deref() == Some(d.then.as_str()) {
            return Some(format!(
                "the drift of {:?} in run {} gives the same digest now as then",
                d.definition, d.run
            ));
        }
    }
    None
}

/// What the record files a verifier found say of a ledger.
#[derive(Default)]
struct Accounts {
    seen: Vec<bool>,
    differ: Vec<usize>,
    /// Records of the period, issued before the ledger was made, that it does not include.
    dropped: Vec<String>,
    /// Files the ledger does not account for: not records, or not read, and not left out as such.
    unaccounted: Vec<String>,
    /// Records of the period issued after the ledger was made.
    later: u64,
    /// What each file read whole is, by its SHA-256: the record's run, or `None` if it is none.
    opened: HashMap<String, Option<Run>>,
}

fn shown(names: &[String]) -> String {
    let mut text: Vec<String> = names.iter().take(10).cloned().collect();
    if names.len() > 10 {
        text.push(format!("and {} more", names.len() - 10));
    }
    text.join(", ")
}

/// The checks, against the record files in `paths`, that each run's record is there and gives
/// the measures the ledger holds (`receipts`); that every file found is accounted for, and no
/// record of the period made before the ledger is missing from it, whatever the ledger says it
/// left out (`complete`); and that each file left out with its digest was left out for the
/// reason it gives (`excluded`).
///
/// # Errors
///
/// As [`files::gather`].
pub fn receipt_checks(
    ledger: &Ledger,
    paths: &[PathBuf],
    deadline: &Deadline,
) -> Result<Vec<Check>, Error> {
    let head = &ledger.head;
    let included: HashMap<&str, usize> = ledger
        .runs
        .iter()
        .enumerate()
        .map(|(i, r)| (r.receipt.as_str(), i))
        .collect();
    let mut left_by_sha: HashMap<&str, Vec<&str>> = HashMap::new();
    let mut left_unread: HashSet<&str> = HashSet::new();
    for e in &head.excluded {
        match &e.sha256 {
            Some(sha) => left_by_sha.entry(sha).or_default().push(&e.reason),
            None => {
                left_unread.insert(&e.file);
            }
        }
    }
    let mut accounts = Accounts {
        seen: vec![false; ledger.runs.len()],
        ..Accounts::default()
    };
    files::gather(paths, deadline, |file| {
        let bytes = match file.bytes {
            Ok(bytes) => bytes,
            Err(_) => {
                if !left_unread.contains(file.name.as_str()) {
                    accounts.unaccounted.push(file.name);
                }
                return Ok(());
            }
        };
        let sha = sha256_hex(&bytes);
        let run = record::measured(&bytes).ok();
        match &run {
            None => {
                let listed = left_by_sha
                    .get(sha.as_str())
                    .is_some_and(|codes| codes.contains(&MALFORMED));
                if !listed {
                    accounts.unaccounted.push(file.name);
                }
            }
            Some(run) => {
                if let Some(&at) = included.get(run.receipt.as_str()) {
                    accounts.seen[at] = true;
                    if run != &ledger.runs[at] {
                        accounts.differ.push(at);
                    }
                } else if !in_period(run, &head.from, &head.to) {
                } else if run.issued > head.created {
                    accounts.later += 1;
                } else {
                    accounts.dropped.push(file.name);
                }
            }
        }
        accounts.opened.insert(sha, run);
        Ok(())
    })?;
    let missing = accounts.seen.iter().filter(|s| !**s).count();
    let mut checks = Vec::new();
    checks.push(if missing == 0 && accounts.differ.is_empty() {
        Check::new(
            "receipts",
            true,
            format!(
                "every run's record was found and gives the measures the ledger holds ({} runs)",
                ledger.runs.len()
            ),
        )
    } else {
        let mut parts = Vec::new();
        if missing > 0 {
            parts.push(format!("{missing} runs' records were not found"));
        }
        if !accounts.differ.is_empty() {
            let runs: Vec<String> = accounts.differ.iter().map(|i| format!("run {i}")).collect();
            parts.push(format!(
                "{} records do not give the measures the ledger holds ({})",
                runs.len(),
                shown(&runs)
            ));
        }
        Check::new("receipts", false, parts.join("; "))
    });
    let later = if accounts.later > 0 {
        format!(
            "; {} records of the period issued after the ledger was made are not covered by it",
            accounts.later
        )
    } else {
        String::new()
    };
    checks.push(
        if accounts.dropped.is_empty() && accounts.unaccounted.is_empty() {
            Check::new(
                "complete",
                true,
                format!(
                    "every file found is accounted for, and no record of the period made before \
                     the ledger is missing from it{later}"
                ),
            )
        } else {
            let mut parts = Vec::new();
            if !accounts.dropped.is_empty() {
                parts.push(format!(
                    "{} records of the period, made before the ledger, are not in it, whatever it \
                     says it left out: {}",
                    accounts.dropped.len(),
                    shown(&accounts.dropped)
                ));
            }
            if !accounts.unaccounted.is_empty() {
                parts.push(format!(
                    "{} files the ledger does not account for, which cannot be dated: {}",
                    accounts.unaccounted.len(),
                    shown(&accounts.unaccounted)
                ));
            }
            Check::new("complete", false, format!("{}{later}", parts.join("; ")))
        },
    );
    let mut wrong = Vec::new();
    let mut absent = 0usize;
    for e in &head.excluded {
        let Some(sha) = &e.sha256 else { continue };
        let Some(opened) = accounts.opened.get(sha) else {
            absent += 1;
            continue;
        };
        let holds = match (e.reason.as_str(), opened) {
            (MALFORMED, None) => true,
            (DUPLICATE, Some(run)) => {
                included.contains_key(run.receipt.as_str())
                    || !in_period(run, &head.from, &head.to)
                    || run.issued > head.created
            }
            (LATE, Some(run)) => in_period(run, &head.from, &head.to) && run.issued > head.created,
            _ => false,
        };
        if !holds {
            wrong.push(format!("{} ({})", e.file, e.reason));
        }
    }
    let unfound = if absent > 0 {
        format!("; {absent} files it left out were not among the files given")
    } else {
        String::new()
    };
    checks.push(if wrong.is_empty() {
        Check::new(
            "excluded",
            true,
            format!("each file left out that was found is what the ledger says it is{unfound}"),
        )
    } else {
        Check::new(
            "excluded",
            false,
            format!(
                "{} files left out are not what the ledger says: {}{unfound}",
                wrong.len(),
                shown(&wrong)
            ),
        )
    });
    Ok(checks)
}

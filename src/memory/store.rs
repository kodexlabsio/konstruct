//! The store: items, their pins and status, the key index, invalidation and observations.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::io::Write;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

/// The version of `index.json` and of an object file.
pub const FORMAT_VERSION: u32 = 1;
/// The most items a store holds.
pub const MAX_ITEMS: usize = 200_000;
/// The most pins one item holds.
pub const MAX_PINS: usize = 512;
/// The longest key or digest of a pin, in bytes.
pub const MAX_KEY: usize = 2_000;
/// The longest body of an item, as JSON text, in bytes.
pub const MAX_BODY: usize = 256 * 1024;
/// The longest summary of an item, in bytes: what recall searches.
pub const MAX_SUMMARY: usize = 4_096;
/// The largest `index.json` read, in bytes.
pub const MAX_INDEX: u64 = 512 * 1024 * 1024;
/// The values of one metric kept, the latest last.
pub const MAX_OBSERVATIONS: usize = 1_000;
/// The fewest values a band is drawn from.
pub const MIN_OBSERVATIONS: usize = 4;

/// What the store refused, or could not read or write.
#[derive(Debug)]
pub enum StoreError {
    /// The input is past a bound or malformed.
    Invalid(String),
    /// The file system failed.
    Io(std::io::Error, PathBuf),
}

impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(why) => f.write_str(why),
            Self::Io(error, path) => write!(f, "{}: {error}", path.display()),
        }
    }
}

impl std::error::Error for StoreError {}

fn invalid<T>(why: impl Into<String>) -> Result<T, StoreError> {
    Err(StoreError::Invalid(why.into()))
}

/// A fact an item rests on: its key and its digest when the item was stored.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Pin {
    pub key: String,
    pub digest: String,
}

/// A pinned fact that is no longer as it was: `after` is None when it is gone.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Change {
    pub key: String,
    pub before: String,
    pub after: Option<String>,
}

/// Whether an item may be recalled as fact.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    /// Every fact it rests on is as it was.
    Fresh,
    /// A fact it rests on changed; `changes` says which and how.
    Stale,
    /// Re-verified and replaced by a newer item (`replaced_by`).
    Superseded,
    /// Taken out of memory, with a reason.
    Dropped,
}

impl Status {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Fresh => "fresh",
            Self::Stale => "stale",
            Self::Superseded => "superseded",
            Self::Dropped => "dropped",
        }
    }

    pub fn parse(text: &str) -> Option<Self> {
        match text {
            "fresh" => Some(Self::Fresh),
            "stale" => Some(Self::Stale),
            "superseded" => Some(Self::Superseded),
            "dropped" => Some(Self::Dropped),
            _ => None,
        }
    }
}

/// One item as the index holds it: everything but its body, which its object file holds.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Entry {
    pub id: String,
    pub kind: String,
    /// Its place in the order items were stored, from 1.
    pub seq: u64,
    pub summary: String,
    pub pins: Vec<Pin>,
    pub status: Status,
    #[serde(default)]
    pub changes: Vec<Change>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub replaced_by: Option<String>,
}

#[derive(Serialize, Deserialize)]
struct IndexFile {
    format_version: u32,
    seq: u64,
    items: Vec<Entry>,
    #[serde(default)]
    observations: BTreeMap<String, Vec<f64>>,
}

/// What one invalidation found: each item it made stale, by its place in [`Store::entries`],
/// with the changes that did, and how many keys and pins it looked at.
#[derive(Debug, Default)]
pub struct Invalidation {
    pub stale: Vec<(usize, Vec<Change>)>,
    pub keys_visited: usize,
    pub pins_visited: usize,
}

/// The range a metric's next value is expected in, from the values it was observed at.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Band {
    pub count: usize,
    pub mean: f64,
    pub deviation: f64,
    pub low: f64,
    pub high: f64,
    pub min: f64,
    pub max: f64,
}

/// The hex SHA-256 of `bytes`.
pub fn digest_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut hex = String::with_capacity(64);
    for byte in digest {
        hex.push(char::from(b"0123456789abcdef"[usize::from(byte >> 4)]));
        hex.push(char::from(b"0123456789abcdef"[usize::from(byte & 15)]));
    }
    hex
}

/// `value` as JSON with every object's keys sorted and no spaces: the same value always has the
/// same text, whatever order its keys were given in.
pub fn canonical(value: &Value) -> String {
    let mut out = String::new();
    write_canonical(value, &mut out);
    out
}

fn write_canonical(value: &Value, out: &mut String) {
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            out.push('{');
            for (at, key) in keys.into_iter().enumerate() {
                if at > 0 {
                    out.push(',');
                }
                out.push_str(&Value::String(key.clone()).to_string());
                out.push(':');
                if let Some(item) = map.get(key) {
                    write_canonical(item, out);
                }
            }
            out.push('}');
        }
        Value::Array(items) => {
            out.push('[');
            for (at, item) in items.iter().enumerate() {
                if at > 0 {
                    out.push(',');
                }
                write_canonical(item, out);
            }
            out.push(']');
        }
        other => out.push_str(&other.to_string()),
    }
}

/// The id of an item: the SHA-256 of its kind, body, pins and summary, written canonically, cut to
/// 32 digits (128 bits). An object written before items held their summary has none.
pub(super) fn item_id(kind: &str, body: &Value, pins: &[Pin], summary: Option<&str>) -> String {
    let pins: Vec<Value> = pins
        .iter()
        .map(|p| {
            Value::Array(vec![
                Value::String(p.key.clone()),
                Value::String(p.digest.clone()),
            ])
        })
        .collect();
    let mut whole = serde_json::Map::new();
    whole.insert("kind".into(), Value::String(kind.into()));
    whole.insert("body".into(), body.clone());
    whole.insert("pins".into(), Value::Array(pins));
    if let Some(summary) = summary {
        whole.insert("summary".into(), Value::String(summary.into()));
    }
    let mut id = digest_hex(canonical(&Value::Object(whole)).as_bytes());
    id.truncate(32);
    id
}

fn is_id(text: &str) -> bool {
    text.len() == 32
        && text
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// A memory: its items, the index of their pinned keys, and the metrics' observations.
pub struct Store {
    directory: PathBuf,
    seq: u64,
    items: Vec<Entry>,
    by_id: HashMap<String, usize>,
    /// Each distinct pinned key once, in the order it was first pinned.
    keys: Vec<String>,
    key_index: HashMap<String, usize>,
    /// Each item's pins as indexes into `keys`.
    pinned: Vec<Vec<usize>>,
    observations: BTreeMap<String, Vec<f64>>,
    /// The items this store added or changed the status of since it was opened or saved: what a
    /// save writes over the index another store may have saved meanwhile.
    touched: HashSet<String>,
    /// The values observed since it was opened or saved, by metric.
    observed_now: BTreeMap<String, Vec<f64>>,
}

impl Store {
    /// The store in `directory`, empty when it holds none yet. Nothing is written until
    /// [`Store::save`] or [`Store::add`].
    pub fn open(directory: &Path) -> Result<Self, StoreError> {
        no_link(directory)?;
        let mut store = Self {
            directory: directory.to_path_buf(),
            seq: 0,
            items: Vec::new(),
            by_id: HashMap::new(),
            keys: Vec::new(),
            key_index: HashMap::new(),
            pinned: Vec::new(),
            observations: BTreeMap::new(),
            touched: HashSet::new(),
            observed_now: BTreeMap::new(),
        };
        if let Some(index) = read_index(directory)? {
            store.load(index)?;
        }
        Ok(store)
    }

    /// Hold `index` in place of what the store held.
    fn load(&mut self, index: IndexFile) -> Result<(), StoreError> {
        let path = self.directory.join("index.json");
        if index.items.len() > MAX_ITEMS {
            return invalid(format!(
                "{} holds more than {MAX_ITEMS} items",
                path.display()
            ));
        }
        self.items.clear();
        self.by_id.clear();
        self.keys.clear();
        self.key_index.clear();
        self.pinned.clear();
        self.seq = index.seq;
        self.observations = index.observations;
        for entry in index.items {
            if !is_id(&entry.id) || self.by_id.contains_key(&entry.id) {
                return invalid(format!("{} holds a bad or repeated id", path.display()));
            }
            check_pins(&entry.pins)?;
            self.insert(entry);
        }
        Ok(())
    }

    fn insert(&mut self, entry: Entry) {
        let mut pinned = Vec::with_capacity(entry.pins.len());
        for pin in &entry.pins {
            let at = match self.key_index.get(&pin.key) {
                Some(&at) => at,
                None => {
                    self.keys.push(pin.key.clone());
                    self.key_index.insert(pin.key.clone(), self.keys.len() - 1);
                    self.keys.len() - 1
                }
            };
            pinned.push(at);
        }
        self.by_id.insert(entry.id.clone(), self.items.len());
        self.pinned.push(pinned);
        self.items.push(entry);
    }

    pub fn directory(&self) -> &Path {
        &self.directory
    }

    /// Every item, in the order stored.
    pub fn entries(&self) -> &[Entry] {
        &self.items
    }

    pub fn entry(&self, id: &str) -> Option<&Entry> {
        self.by_id.get(id).and_then(|&at| self.items.get(at))
    }

    /// Each distinct key a fresh item is pinned to, in the order first pinned: the facts whose
    /// digests [`Store::invalidate`] needs.
    pub fn live_keys(&self) -> Vec<String> {
        let mut wanted = vec![false; self.keys.len()];
        for (entry, pinned) in self.items.iter().zip(&self.pinned) {
            if entry.status == Status::Fresh {
                for &at in pinned {
                    if let Some(slot) = wanted.get_mut(at) {
                        *slot = true;
                    }
                }
            }
        }
        self.keys
            .iter()
            .zip(wanted)
            .filter(|&(_, wanted)| wanted)
            .map(|(key, _)| key.clone())
            .collect()
    }

    /// Store an item, written to its object file at once. Returns its id and whether it is new;
    /// the same kind, body and pins give the same id, and are stored once.
    pub fn add(
        &mut self,
        kind: &str,
        body: &str,
        pins: Vec<Pin>,
        summary: &str,
    ) -> Result<(String, bool), StoreError> {
        if kind.is_empty()
            || kind.len() > 40
            || !kind.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
        {
            return invalid("a kind is a short word of lower-case letters");
        }
        if body.len() > MAX_BODY {
            return invalid(format!("an item's body is longer than {MAX_BODY} bytes"));
        }
        let body: Value = serde_json::from_str(body)
            .map_err(|e| StoreError::Invalid(format!("an item's body is not JSON: {e}")))?;
        check_pins(&pins)?;
        let mut pins = pins;
        pins.sort_by(|a, b| a.key.cmp(&b.key).then_with(|| a.digest.cmp(&b.digest)));
        pins.dedup();
        let summary = cut(summary, MAX_SUMMARY);
        let id = item_id(kind, &body, &pins, Some(&summary));
        if self.by_id.contains_key(&id) {
            // The same content, pinned to the facts as they are now, was verified again: whatever
            // happened to it since, it holds.
            let entry = self.entry_mut(&id)?;
            if entry.status != Status::Fresh {
                entry.status = Status::Fresh;
                entry.changes.clear();
                entry.reason = None;
                entry.replaced_by = None;
                self.touched.insert(id.clone());
            }
            return Ok((id, false));
        }
        if self.items.len() >= MAX_ITEMS {
            return invalid(format!(
                "the memory holds {MAX_ITEMS} items; drop some first"
            ));
        }
        let mut object = serde_json::Map::new();
        object.insert("format_version".into(), Value::from(FORMAT_VERSION));
        object.insert("id".into(), Value::String(id.clone()));
        object.insert("kind".into(), Value::String(kind.into()));
        object.insert("body".into(), body);
        object.insert(
            "pins".into(),
            serde_json::to_value(&pins).map_err(|e| StoreError::Invalid(e.to_string()))?,
        );
        object.insert("summary".into(), Value::String(summary.clone()));
        let path = self.object_path(&id);
        let objects = self.directory.join("objects");
        no_link(&objects)?;
        if let Some(parent) = path.parent() {
            no_link(parent)?;
        }
        write_private(&path, canonical(&Value::Object(object)).as_bytes())?;
        self.seq += 1;
        self.touched.insert(id.clone());
        self.insert(Entry {
            id: id.clone(),
            kind: kind.into(),
            seq: self.seq,
            summary,
            pins,
            status: Status::Fresh,
            changes: Vec::new(),
            reason: None,
            replaced_by: None,
        });
        Ok((id, true))
    }

    fn object_path(&self, id: &str) -> PathBuf {
        let (head, rest) = id.split_at(2.min(id.len()));
        self.directory
            .join("objects")
            .join(head)
            .join(format!("{rest}.json"))
    }

    /// The body of an item, as JSON text, read from its object file.
    pub fn body(&self, id: &str) -> Result<String, StoreError> {
        let Some(entry) = self.entry(id) else {
            return invalid(format!("no item {id}"));
        };
        let path = self.object_path(id);
        let meta = std::fs::symlink_metadata(&path).map_err(|e| StoreError::Io(e, path.clone()))?;
        if !meta.file_type().is_file() || meta.len() > (MAX_BODY as u64) * 8 {
            return invalid(format!(
                "the object of {id} is not a regular file of its size"
            ));
        }
        let text = std::fs::read(&path).map_err(|e| StoreError::Io(e, path.clone()))?;
        let object: Value = serde_json::from_slice(&text)
            .map_err(|e| StoreError::Invalid(format!("the object of {id} cannot be read: {e}")))?;
        let body = object
            .get("body")
            .ok_or_else(|| StoreError::Invalid(format!("the object of {id} has no body")))?;
        let kind = object
            .get("kind")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let pins: Vec<Pin> = object
            .get("pins")
            .cloned()
            .map(serde_json::from_value)
            .transpose()
            .map_err(|e| StoreError::Invalid(format!("the object of {id} has bad pins: {e}")))?
            .unwrap_or_default();
        let summary = match object.get("summary") {
            None => None,
            Some(Value::String(summary)) => Some(summary.as_str()),
            Some(_) => return invalid(format!("the object of {id} has a bad summary")),
        };
        // The object is the item's content: one that no longer hashes to its id was altered, and
        // so was an index whose summary of it is not the object's.
        if item_id(kind, body, &pins, summary) != id {
            return invalid(format!("the object of {id} does not match its id"));
        }
        if summary.is_some_and(|summary| summary != entry.summary) {
            return invalid(format!(
                "the summary of {id} in the index does not match its object"
            ));
        }
        Ok(canonical(body))
    }

    /// Mark stale every fresh item one of whose pins no longer has its digest in `current`.
    /// A key `current` does not hold, or holds as None, is a fact that is gone. Each distinct key
    /// is looked up once and each pin visited once.
    pub fn invalidate(&mut self, current: &HashMap<String, Option<String>>) -> Invalidation {
        let mut found = Invalidation::default();
        let now: Vec<Option<Option<&String>>> = self
            .keys
            .iter()
            .map(|key| {
                found.keys_visited += 1;
                Some(current.get(key).and_then(Option::as_ref))
            })
            .collect();
        self.mark(&now, &mut found);
        found
    }

    /// Mark stale every fresh item pinned to a key `changes` names, where the pin's digest is the
    /// one the change says was before: the invalidation of a diff, linear in the diff and in the
    /// pins of the store.
    pub fn apply(&mut self, changes: &[Change]) -> Invalidation {
        let mut found = Invalidation::default();
        let mut now: Vec<Option<Option<&String>>> = vec![None; self.keys.len()];
        for change in changes {
            found.keys_visited += 1;
            if let Some(&at) = self.key_index.get(&change.key)
                && let Some(slot) = now.get_mut(at)
            {
                *slot = Some(change.after.as_ref());
            }
        }
        self.mark(&now, &mut found);
        found
    }

    /// `now` holds, by key index, None for a key not looked at, or the key's digest now (None
    /// within when the fact is gone).
    fn mark(&mut self, now: &[Option<Option<&String>>], found: &mut Invalidation) {
        for (at, (entry, pinned)) in self.items.iter_mut().zip(&self.pinned).enumerate() {
            if entry.status != Status::Fresh {
                continue;
            }
            let mut changes = Vec::new();
            for (pin, &key) in entry.pins.iter().zip(pinned) {
                found.pins_visited += 1;
                let Some(Some(state)) = now.get(key) else {
                    continue;
                };
                if state.map(String::as_str) != Some(pin.digest.as_str()) {
                    changes.push(Change {
                        key: pin.key.clone(),
                        before: pin.digest.clone(),
                        after: state.cloned(),
                    });
                }
            }
            if !changes.is_empty() {
                entry.status = Status::Stale;
                entry.changes = changes.clone();
                self.touched.insert(entry.id.clone());
                found.stale.push((at, changes));
            }
        }
    }

    /// The changes from `before` to `after`, two maps of a fact's key to its digest: each key of
    /// `before` that `after` holds with another digest, or not at all. Linear in both.
    pub fn diff(before: &HashMap<String, String>, after: &HashMap<String, String>) -> Vec<Change> {
        let mut keys: Vec<&String> = before.keys().collect();
        keys.sort();
        keys.into_iter()
            .filter_map(|key| {
                let was = before.get(key)?;
                let now = after.get(key);
                (now != Some(was)).then(|| Change {
                    key: key.clone(),
                    before: was.clone(),
                    after: now.cloned(),
                })
            })
            .collect()
    }

    /// Take an item out of memory, with the reason.
    pub fn drop_item(&mut self, id: &str, reason: &str) -> Result<(), StoreError> {
        let entry = self.entry_mut(id)?;
        entry.status = Status::Dropped;
        entry.reason = Some(cut(reason, MAX_SUMMARY));
        self.touched.insert(id.to_string());
        Ok(())
    }

    /// Mark `old` replaced by `new`, an item that re-verified it.
    pub fn supersede(&mut self, old: &str, new: &str) -> Result<(), StoreError> {
        if !self.by_id.contains_key(new) {
            return invalid(format!("no item {new}"));
        }
        if old == new {
            return invalid("an item does not replace itself");
        }
        let entry = self.entry_mut(old)?;
        entry.status = Status::Superseded;
        entry.replaced_by = Some(new.to_string());
        self.touched.insert(old.to_string());
        Ok(())
    }

    fn entry_mut(&mut self, id: &str) -> Result<&mut Entry, StoreError> {
        match self.by_id.get(id).copied() {
            Some(at) => self
                .items
                .get_mut(at)
                .ok_or_else(|| StoreError::Invalid(format!("no item {id}"))),
            None => invalid(format!("no item {id}")),
        }
    }

    /// The items whose summary holds the most of `words` (lower case), best first and then the
    /// latest first; `statuses` limits them. With no words, the latest.
    pub fn search(&self, words: &[String], statuses: &[Status], limit: usize) -> Vec<usize> {
        let mut scored: Vec<(usize, usize)> = Vec::new();
        for (at, entry) in self.items.iter().enumerate() {
            if !statuses.is_empty() && !statuses.contains(&entry.status) {
                continue;
            }
            let score = if words.is_empty() {
                1
            } else {
                let text = entry.summary.to_lowercase();
                words
                    .iter()
                    .filter(|w| !w.is_empty() && text.contains(w.as_str()))
                    .count()
            };
            if score > 0 {
                scored.push((score, at));
            }
        }
        scored.sort_by(|a, b| b.0.cmp(&a.0).then(b.1.cmp(&a.1)));
        scored.into_iter().take(limit).map(|(_, at)| at).collect()
    }

    /// Keep a value a metric was observed at.
    pub fn observe(&mut self, metric: &str, value: f64) -> Result<(), StoreError> {
        if metric.is_empty() || metric.len() > MAX_KEY {
            return invalid("a metric is named by a key of up to 2,000 bytes");
        }
        if !value.is_finite() {
            return invalid("an observed value is a finite number");
        }
        if !self.observations.contains_key(metric) && self.observations.len() >= MAX_ITEMS {
            return invalid("the memory observes too many metrics");
        }
        keep_observed(&mut self.observations, metric, &[value]);
        keep_observed(&mut self.observed_now, metric, &[value]);
        Ok(())
    }

    /// The range a metric's next value is expected in: the mean of the values observed, give or
    /// take `width` standard deviations, and never narrower than the values seen; None below
    /// [`MIN_OBSERVATIONS`] values.
    pub fn band(&self, metric: &str, width: f64) -> Option<Band> {
        let values = self.observations.get(metric)?;
        if values.len() < MIN_OBSERVATIONS || !width.is_finite() || width < 0.0 {
            return None;
        }
        let count = values.len();
        let mean = values.iter().sum::<f64>() / count as f64;
        let variance = values.iter().map(|v| (v - mean) * (v - mean)).sum::<f64>() / count as f64;
        let deviation = variance.sqrt();
        let min = values.iter().copied().fold(f64::INFINITY, f64::min);
        let max = values.iter().copied().fold(f64::NEG_INFINITY, f64::max);
        Some(Band {
            count,
            mean,
            deviation,
            low: (mean - width * deviation).min(min),
            high: (mean + width * deviation).max(max),
            min,
            max,
        })
    }

    pub fn observed(&self, metric: &str) -> &[f64] {
        self.observations.get(metric).map_or(&[], Vec::as_slice)
    }

    /// Write `index.json` whole, readable by its owner alone, over what another store saved since
    /// this one read it: under a lock on the memory, the index as it is now, with each item this
    /// store added or changed the status of as this store holds it, and the values it observed
    /// added. A stale mark another store saved is kept unless this one changed that item since.
    /// The store then holds what it wrote.
    pub fn save(&mut self) -> Result<(), StoreError> {
        no_link(&self.directory)?;
        private_directory(&self.directory)?;
        let _lock = Lock::take(&self.directory)?;
        let mut index = read_index(&self.directory)?.unwrap_or(IndexFile {
            format_version: FORMAT_VERSION,
            seq: 0,
            items: Vec::new(),
            observations: BTreeMap::new(),
        });
        let on_disk: HashMap<String, usize> = index
            .items
            .iter()
            .enumerate()
            .map(|(at, entry)| (entry.id.clone(), at))
            .collect();
        for entry in &self.items {
            match on_disk.get(&entry.id) {
                Some(&at) => {
                    if self.touched.contains(&entry.id)
                        && let Some(slot) = index.items.get_mut(at)
                    {
                        *slot = entry.clone();
                    }
                }
                None => {
                    index.seq += 1;
                    index.items.push(Entry {
                        seq: index.seq,
                        ..entry.clone()
                    });
                }
            }
        }
        for (metric, values) in &self.observed_now {
            keep_observed(&mut index.observations, metric, values);
        }
        index.format_version = FORMAT_VERSION;
        let text =
            serde_json::to_vec_pretty(&index).map_err(|e| StoreError::Invalid(e.to_string()))?;
        self.load(index)?;
        write_private(&self.directory.join("index.json"), &text)?;
        self.touched.clear();
        self.observed_now.clear();
        Ok(())
    }
}

/// Add `values` to those kept of `metric`, the latest last, at most [`MAX_OBSERVATIONS`].
fn keep_observed(into: &mut BTreeMap<String, Vec<f64>>, metric: &str, values: &[f64]) {
    let kept = into.entry(metric.to_string()).or_default();
    kept.extend_from_slice(values);
    if kept.len() > MAX_OBSERVATIONS {
        let extra = kept.len() - MAX_OBSERVATIONS;
        kept.drain(..extra);
    }
}

/// The index in `directory`, None when there is none yet.
fn read_index(directory: &Path) -> Result<Option<IndexFile>, StoreError> {
    let path = directory.join("index.json");
    let meta = match std::fs::symlink_metadata(&path) {
        Ok(meta) => meta,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(StoreError::Io(error, path)),
    };
    if !meta.file_type().is_file() {
        return invalid(format!("{} is not a regular file", path.display()));
    }
    if meta.len() > MAX_INDEX {
        return invalid(format!(
            "{} is larger than {MAX_INDEX} bytes",
            path.display()
        ));
    }
    let text = std::fs::read(&path).map_err(|e| StoreError::Io(e, path.clone()))?;
    let index: IndexFile = serde_json::from_slice(&text)
        .map_err(|e| StoreError::Invalid(format!("{} cannot be read: {e}", path.display())))?;
    if index.format_version > FORMAT_VERSION {
        return invalid(format!(
            "{} is format {}, newer than this Konstruct reads ({FORMAT_VERSION})",
            path.display(),
            index.format_version
        ));
    }
    Ok(Some(index))
}

/// The lock a save holds on a memory, so that two saves read and write the index one at a time:
/// an advisory lock on `.lock` in its directory, released when dropped.
struct Lock {
    #[cfg(unix)]
    _file: std::fs::File,
}

impl Lock {
    /// How long a save waits for another to finish, in steps of [`Lock::STEP`].
    const TRIES: u32 = 1_000;
    const STEP: std::time::Duration = std::time::Duration::from_millis(10);

    #[cfg(unix)]
    fn take(directory: &Path) -> Result<Self, StoreError> {
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::OpenOptionsExt;

        let path = directory.join(".lock");
        let file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)
            .map_err(|e| StoreError::Io(e, path.clone()))?;
        for _ in 0..Self::TRIES {
            // SAFETY: the descriptor is the open file's, which outlives the call.
            if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
                return Ok(Self { _file: file });
            }
            let error = std::io::Error::last_os_error();
            if error.kind() != std::io::ErrorKind::WouldBlock {
                return Err(StoreError::Io(error, path));
            }
            std::thread::sleep(Self::STEP);
        }
        Err(StoreError::Io(
            std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "another process holds the memory's lock",
            ),
            path,
        ))
    }

    #[cfg(not(unix))]
    fn take(_directory: &Path) -> Result<Self, StoreError> {
        Ok(Self {})
    }
}

/// Refuse `path` when it is a link: what the store writes stays in its directory.
fn no_link(path: &Path) -> Result<(), StoreError> {
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_symlink() => invalid(format!(
            "{} is a link: Konstruct does not write through one",
            path.display()
        )),
        Ok(_) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(StoreError::Io(error, path.to_path_buf())),
    }
}

fn check_pins(pins: &[Pin]) -> Result<(), StoreError> {
    if pins.len() > MAX_PINS {
        return invalid(format!("an item holds more than {MAX_PINS} pins"));
    }
    for pin in pins {
        if pin.key.is_empty() || pin.key.len() > MAX_KEY || pin.digest.len() > MAX_KEY {
            return invalid("a pin is a key and a digest of up to 2,000 bytes each");
        }
    }
    Ok(())
}

/// `text` cut at a character boundary to at most `limit` bytes.
fn cut(text: &str, limit: usize) -> String {
    if text.len() <= limit {
        return text.to_string();
    }
    let mut end = limit;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    text.get(..end).unwrap_or_default().to_string()
}

/// Create a directory readable by its owner alone, with its parents.
fn private_directory(path: &Path) -> Result<(), StoreError> {
    let mut builder = std::fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder
        .create(path)
        .map_err(|e| StoreError::Io(e, path.to_path_buf()))
}

/// Put `bytes` at `path` whole: written to a new file beside it, readable by its owner alone and
/// never through a link, then renamed into place.
fn write_private(path: &Path, bytes: &[u8]) -> Result<(), StoreError> {
    let parent = path.parent().unwrap_or(Path::new("."));
    private_directory(parent)?;
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("item");
    let mut last = None;
    for attempt in 0u32..100 {
        let candidate = parent.join(format!(".{name}.{}.{attempt}.tmp", std::process::id()));
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600).custom_flags(libc::O_NOFOLLOW);
        }
        match options.open(&candidate) {
            Ok(mut file) => {
                let written = file.write_all(bytes).and_then(|()| file.sync_data());
                drop(file);
                let renamed = written.and_then(|()| std::fs::rename(&candidate, path));
                if let Err(error) = renamed {
                    let _ = std::fs::remove_file(&candidate);
                    return Err(StoreError::Io(error, path.to_path_buf()));
                }
                return Ok(());
            }
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => last = Some(error),
            Err(error) => return Err(StoreError::Io(error, candidate)),
        }
    }
    Err(StoreError::Io(
        last.unwrap_or_else(|| std::io::Error::other("no unused temporary name")),
        path.to_path_buf(),
    ))
}

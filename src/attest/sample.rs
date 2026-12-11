//! A sample of a ledger's runs, drawn from its root and a seed of the sampler's own, each run
//! opened with its record and its path to the root.
//!
//! The draw is `konstruct assure`'s and the proofs': by money at stake, a start the seed draws and
//! then a point at every interval of the total (`crate::proof::sample::systematic`), each landing
//! on the run that covers it, so every run whose stake is at least the interval is drawn; or
//! uniformly, distinct runs the seed picks (`crate::proof::sample::indices`). The seed is
//! BLAKE2b-256 of the domain, the root and the sampler's bytes. The sampler chooses its bytes,
//! at least [`MIN_SEED`] of them, after it has received the signed ledger, or takes them from a
//! public beacon published after the ledger was signed: the ledger's maker, who signed the root
//! first, then cannot choose the sample, and anyone can draw it again. A sampler confirms the seed
//! it chose, and the ledger it received, when it verifies the sample.
//!
//! A sample holds the ledger's signed head as text, its id and signature, the draw, and for each
//! run drawn its line, its record's measured part and seal, and its path; with `full`, the whole
//! record too. Its check needs nothing else: the head's id and signature, the draw recomputed
//! from the head's root, each run's digest from its measured part and seal, its measures from its
//! measured part, and each path climbed to the root with the totals at its top. The measured part
//! opens the numbers the run stated and the cells they were computed from; the rest of the
//! receipt (its rows, SQL, question, prose and patch) travels only with `full`.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::PathBuf;

use serde_json::Value;

use super::files;
use super::ledger::{
    self, Check, Head, Signed, fields, read_run, read_signed, run_line, signed_text,
};
use super::record::{self, Run};
use super::time::day_of;
use super::tree::{Sibling, Tree, climb};
use super::{Error, FORMAT, FORMAT_VERSION, json};
use crate::handshake::group::Deadline;
use crate::handshake::wire::{Object, quoted};
use crate::handshake::{base64, hex, unhex};
use crate::proof::sample::{indices, systematic};
use crate::proof::tree::{Hash, digest};

/// The domain of a sample's seed.
pub const SEED_DOMAIN: &[u8] = b"konstruct-attest-sample\0";
/// The most points or runs a sample may ask for.
pub const MAX_SAMPLE: u64 = 1000;
/// The longest seed a sampler may give, in bytes.
pub const MAX_SEED: usize = 256;
/// The shortest seed a sampler may give, in bytes: fewer would let the ledger's maker try every
/// seed a sampler might choose.
pub const MIN_SEED: usize = 16;

/// How the runs are drawn.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Selection {
    /// By money at stake: monetary unit sampling.
    Value,
    /// Uniformly over the runs.
    Uniform,
}

impl Selection {
    pub fn parse(name: &str) -> Option<Selection> {
        match name {
            "value" => Some(Selection::Value),
            "uniform" => Some(Selection::Uniform),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Selection::Value => "value",
            Selection::Uniform => "uniform",
        }
    }
}

/// The seed a sample is drawn from.
pub fn seed(root: &Hash, extra: &[u8]) -> Hash {
    digest(&[
        SEED_DOMAIN,
        root,
        &(extra.len() as u64).to_be_bytes(),
        extra,
    ])
}

/// The runs a draw picks, each with the points of the total that landed on it (none for a uniform
/// draw), in the order of the runs.
pub fn draw(
    tree: &Tree,
    root: &Hash,
    selection: Selection,
    size: u64,
    extra: &[u8],
) -> BTreeMap<usize, Vec<u128>> {
    let drawn = seed(root, extra);
    let mut picked: BTreeMap<usize, Vec<u128>> = BTreeMap::new();
    match selection {
        Selection::Value => {
            let mass = tree.root().map_or(0, |r| r.mass);
            for point in systematic(&drawn, root, mass, size) {
                if let Some(at) = tree.find(point) {
                    picked.entry(at).or_default().push(point);
                }
            }
        }
        Selection::Uniform => {
            for at in indices(&drawn, root, tree.leaves() as u64, size) {
                picked.insert(usize::try_from(at).unwrap_or(usize::MAX), Vec::new());
            }
        }
    }
    picked
}

/// One run of a sample.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Item {
    pub index: u64,
    pub points: Vec<u128>,
    pub run: Run,
    pub path: Vec<Sibling>,
    /// The record's measured part, as written.
    pub open: String,
    /// The SHA-256 of the record's receipt.
    pub sealed: String,
    /// The whole record, when the sampler chose to include it.
    pub record: Option<Vec<u8>>,
}

/// A sample.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Sample {
    pub head: String,
    pub id: String,
    pub signed: Signed,
    pub selection: Selection,
    pub seed: Vec<u8>,
    pub size: u64,
    pub items: Vec<Item>,
}

fn item_text(item: &Item) -> String {
    let points: Vec<String> = item.points.iter().map(|p| quoted(&p.to_string())).collect();
    let path: Vec<String> = item
        .path
        .iter()
        .map(|s| {
            let totals: Vec<String> = s.totals.iter().map(u64::to_string).collect();
            format!(
                "{{\"hash\": {}, \"totals\": [{}], \"mass\": {}}}",
                quoted(&hex(&s.hash)),
                totals.join(", "),
                quoted(&s.mass.to_string())
            )
        })
        .collect();
    format!(
        "{{\"index\": {}, \"points\": [{}], \"run\": {}, \"path\": [{}], \"open\": {}, \"sealed\": {}, \"record\": {}}}",
        item.index,
        points.join(", "),
        run_line(&item.run),
        path.join(", "),
        quoted(&item.open),
        quoted(&item.sealed),
        item.record
            .as_ref()
            .map_or_else(|| "null".to_owned(), |r| quoted(&base64::encode(r)))
    )
}

impl Sample {
    pub fn to_text(&self) -> String {
        let mut o = Object::new_as(FORMAT, FORMAT_VERSION, "sample");
        o.text("head", &self.head);
        o.text("id", &self.id);
        o.raw("signature", &signed_text(&self.signed));
        o.text("selection", self.selection.name());
        o.text("seed", &hex(&self.seed));
        o.number("size", self.size);
        let items: Vec<String> = self.items.iter().map(item_text).collect();
        o.raw(
            "items",
            &if items.is_empty() {
                "[]".to_owned()
            } else {
                format!("[\n    {}\n  ]", items.join(",\n    "))
            },
        );
        o.finish()
    }
}

/// Draws a sample of `ledger`'s runs and opens each with its record's measured part from the
/// records in `paths`, and with the whole record when `full`.
///
/// # Errors
///
/// [`Error::Input`] for a size or seed out of bounds, [`Error::Mismatch`] for a ledger that does
/// not hold (its form, counts, totals, root, id or signature), [`Error::Io`] when a drawn run's
/// record is not among the records, and as [`files::gather`] for the files.
#[allow(clippy::too_many_arguments)]
pub fn make(
    ledger_bytes: &[u8],
    paths: &[PathBuf],
    deadline: &Deadline,
    selection: Selection,
    size: u64,
    extra: &[u8],
    full: bool,
) -> Result<Sample, Error> {
    if size == 0 || size > MAX_SAMPLE {
        return Err(Error::Input(format!(
            "a sample asks for 1 to {MAX_SAMPLE} runs or points"
        )));
    }
    if extra.len() < MIN_SEED || extra.len() > MAX_SEED {
        return Err(Error::Input(format!(
            "a seed is {MIN_SEED} to {MAX_SEED} bytes, chosen after the ledger was signed"
        )));
    }
    let ledger = ledger::parse(ledger_bytes)?;
    let mut checks = ledger::structure_checks(&ledger);
    checks.extend(ledger::signature_checks(
        &ledger.head,
        &ledger.id,
        &ledger.signed,
        None,
    ));
    if let Some(failed) = checks.iter().find(|c| !c.ok) {
        return Err(Error::Mismatch(format!(
            "the ledger does not hold, so it is not sampled: {}",
            failed.message
        )));
    }
    let tree = Tree::new(ledger.runs.iter().map(ledger::leaf).collect())?;
    let drawn = draw(&tree, &ledger.head.root, selection, size, extra);
    let wanted: HashSet<&str> = drawn
        .keys()
        .map(|&at| ledger.runs[at].receipt.as_str())
        .collect();
    let mut records: HashMap<String, (record::Record, Option<Vec<u8>>)> = HashMap::new();
    let mut total = 0u64;
    files::gather(paths, deadline, |found| {
        let Ok(bytes) = found.bytes else {
            return Ok(());
        };
        // The digest at the end says which run a record is; only those drawn are read whole.
        let Some(digest) = record::trailing_digest(&bytes) else {
            return Ok(());
        };
        if !wanted.contains(digest) || records.contains_key(digest) {
            return Ok(());
        }
        let Ok(opened) = record::open(&bytes) else {
            return Ok(());
        };
        total += (opened.open_text.len() + if full { bytes.len() } else { 0 }) as u64;
        if total > files::MAX_LEDGER_BYTES / 2 {
            return Err(Error::TooLarge(
                "the sample's records are larger than a sample may hold; ask for fewer".into(),
            ));
        }
        records.insert(opened.digest.clone(), (opened, full.then_some(bytes)));
        Ok(())
    })?;
    let mut items = Vec::new();
    for (at, points) in drawn {
        let run = ledger.runs[at].clone();
        let (opened, whole) = records.remove(&run.receipt).ok_or_else(|| {
            Error::Io(format!(
                "the record of run {at} ({}, issued {}) is not among the records given",
                run.kind, run.issued
            ))
        })?;
        items.push(Item {
            index: at as u64,
            points,
            path: tree.path(at),
            run,
            open: opened.open_text,
            sealed: opened.sealed,
            record: whole,
        });
    }
    Ok(Sample {
        head: ledger::head_text(&ledger.head),
        id: ledger.id,
        signed: ledger.signed,
        selection,
        seed: extra.to_vec(),
        size,
        items,
    })
}

fn read_item(value: &Value) -> Result<Item, Error> {
    let f = fields(value, "sample's run")?;
    let points = f
        .items("points")?
        .iter()
        .map(|p| {
            p.as_str()
                .and_then(|t| t.parse::<u128>().ok())
                .ok_or_else(|| {
                    Error::Malformed("a point of the sample is not a whole number".into())
                })
        })
        .collect::<Result<Vec<_>, _>>()?;
    let path = f
        .items("path")?
        .iter()
        .map(|s| {
            let s = fields(s, "step of a path")?;
            let totals = s
                .items("totals")?
                .iter()
                .map(|t| {
                    t.as_u64().ok_or_else(|| {
                        Error::Malformed("a total of a path is not a whole number".into())
                    })
                })
                .collect::<Result<Vec<_>, _>>()?;
            Ok(Sibling {
                hash: unhex(s.raw_text("hash")?, 32, "a hash of a path")?
                    .try_into()
                    .expect("32 bytes"),
                totals: totals
                    .try_into()
                    .map_err(|_| Error::Malformed("a step of a path has not five totals".into()))?,
                mass: s.raw_text("mass")?.parse().map_err(|_| {
                    Error::Malformed("a mass of a path is not a whole number".into())
                })?,
            })
        })
        .collect::<Result<Vec<_>, Error>>()?;
    Ok(Item {
        index: f.number("index")?,
        points,
        run: read_run(f.get("run")?)?,
        path,
        open: f.raw_text("open")?.to_owned(),
        sealed: f.hex32("sealed")?,
        record: match f.get("record")? {
            Value::Null => None,
            _ => Some(base64::decode(
                f.raw_text("record")?,
                files::MAX_RECORD_BYTES as usize,
                "a record of the sample",
            )?),
        },
    })
}

/// Reads a sample, and refuses one that is not written exactly as Konstruct writes one.
///
/// # Errors
///
/// [`Error::Malformed`] as for a ledger.
pub fn parse(bytes: &[u8]) -> Result<(Sample, Head), Error> {
    let value = json::parse(bytes, "the sample")?;
    let f = fields(&value, "sample")?;
    if f.raw_text("format")? != FORMAT || f.number("format_version")? != FORMAT_VERSION {
        return Err(Error::Malformed(
            "not a Konstruct attest sample of this version".into(),
        ));
    }
    if f.raw_text("kind")? != "sample" {
        return Err(Error::Malformed("this is not an attest sample".into()));
    }
    let head_text = f.raw_text("head")?.to_owned();
    let head = ledger::parse_head(&head_text)?;
    let selection = Selection::parse(f.raw_text("selection")?).ok_or_else(|| {
        Error::Malformed("the sample's selection is neither value nor uniform".into())
    })?;
    let seed_text = f.raw_text("seed")?;
    if seed_text.len() > 2 * MAX_SEED {
        return Err(Error::Malformed("the sample's seed is too long".into()));
    }
    let sample = Sample {
        head: head_text,
        id: f.hex32("id")?,
        signed: read_signed(&f)?,
        selection,
        seed: unhex(seed_text, seed_text.len() / 2, "the seed")?,
        size: f.number("size")?,
        items: f
            .items("items")?
            .iter()
            .map(read_item)
            .collect::<Result<Vec<_>, _>>()?,
    };
    if sample.to_text().as_bytes() != bytes {
        return Err(Error::Malformed(
            "the sample is not written as Konstruct writes one: a key is unknown, moved or \
             repeated, or the spacing was changed"
                .into(),
        ));
    }
    Ok((sample, head))
}

/// What the sampler confirms of a sample: the seed it chose and the id of the ledger it received.
#[derive(Debug, Clone, Copy, Default)]
pub struct Expected<'a> {
    pub seed: Option<&'a [u8]>,
    pub ledger: Option<&'a str>,
}

/// The checks of a sample: the head's id and signature, the draw recomputed from the root and the
/// seed, each run's measured part, measures and path to the root and, when the sampler gives them,
/// the seed it chose and the ledger it received.
pub fn checks(
    sample: &Sample,
    head: &Head,
    pinned: Option<&[u8; 32]>,
    expected: Expected<'_>,
) -> Vec<Check> {
    let mut checks = ledger::signature_checks(head, &sample.id, &sample.signed, pinned);
    if let Some(id) = expected.ledger {
        checks.push(if id == sample.id {
            Check::new("ledger", true, "drawn from the ledger given")
        } else {
            Check::new(
                "ledger",
                false,
                "drawn from another ledger than the one given: one key may sign several ledgers \
                 of a period",
            )
        });
    }
    if let Some(seed) = expected.seed {
        checks.push(if seed == sample.seed.as_slice() {
            Check::new("seed", true, "drawn with the seed given")
        } else {
            Check::new("seed", false, "drawn with another seed than the one given")
        });
    }
    let leaves = head.leaves;
    let mass = head.totals.stake;
    let drawn = seed(&head.root, &sample.seed);
    // The draw, from the head alone: a uniform draw names the runs; a draw by value names points,
    // and each must land on the run that holds it, which the climb's masses decide.
    let draw_ok = if sample.size == 0
        || sample.size > MAX_SAMPLE
        || sample.seed.len() < MIN_SEED
        || sample.seed.len() > MAX_SEED
    {
        false
    } else {
        match sample.selection {
            Selection::Uniform => {
                let wanted = indices(&drawn, &head.root, leaves, sample.size);
                let given: Vec<u64> = sample.items.iter().map(|i| i.index).collect();
                wanted == given && sample.items.iter().all(|i| i.points.is_empty())
            }
            Selection::Value => {
                let expected_points = systematic(&drawn, &head.root, mass, sample.size);
                let mut given: Vec<(u64, u128)> = sample
                    .items
                    .iter()
                    .flat_map(|i| i.points.iter().map(move |p| (i.index, *p)))
                    .collect();
                given.sort_by_key(|&(_, p)| p);
                let indices_in_order = sample.items.windows(2).all(|w| w[0].index < w[1].index);
                indices_in_order
                    && sample.items.iter().all(|i| !i.points.is_empty())
                    && given.iter().map(|&(_, p)| p).collect::<Vec<_>>() == expected_points
            }
        }
    };
    checks.push(if draw_ok {
        Check::new(
            "draw",
            true,
            format!(
                "the runs are the ones the seed and the root draw ({} by {})",
                sample.items.len(),
                sample.selection.name()
            ),
        )
    } else {
        Check::new(
            "draw",
            false,
            format!(
                "the runs are not the ones the seed and the signed root draw, or the seed is not \
                 {MIN_SEED} to {MAX_SEED} bytes"
            ),
        )
    });
    let mut failed = Vec::new();
    for item in &sample.items {
        let why = item_problem(item, head, leaves, mass);
        if let Some(why) = why {
            failed.push(format!("run {}: {why}", item.index));
        }
    }
    checks.push(if failed.is_empty() {
        Check::new(
            "runs",
            true,
            "each run's measured part gives its digest and measures, and its path climbs to the \
             signed root and totals",
        )
    } else {
        let shown: Vec<String> = failed.iter().take(10).cloned().collect();
        Check::new("runs", false, shown.join("; "))
    });
    checks
}

fn item_problem(item: &Item, head: &Head, leaves: u64, mass: u128) -> Option<String> {
    let run = &item.run;
    let (open, digest) = match record::open_part(&run.kind, &run.issued, &item.open, &item.sealed) {
        Ok(found) => found,
        Err(e) => return Some(format!("its measured part cannot be read: {e}")),
    };
    if digest != run.receipt {
        return Some("its measured part and seal are not the record the ledger names".into());
    }
    match record::measure(&run.kind, &run.issued, &digest, &open) {
        Ok(again) if &again == run => {}
        Ok(_) => {
            return Some("its measured part does not give the measures the ledger holds".into());
        }
        Err(e) => return Some(format!("its measured part cannot be measured: {e}")),
    }
    if let Some(whole) = &item.record {
        match record::open(whole) {
            Ok(r) if r.digest == digest && r.open_text == item.open => {}
            Ok(_) => return Some("its record is not the one its measured part is of".into()),
            Err(e) => return Some(format!("its record cannot be read: {e}")),
        }
    }
    if day_of(&item.run.issued) < head.from.as_str() || day_of(&item.run.issued) > head.to.as_str()
    {
        return Some("it was issued outside the period".into());
    }
    let climbed = match climb(ledger::leaf(&item.run), item.index, leaves, &item.path) {
        Ok(climbed) => climbed,
        Err(e) => return Some(e.to_string()),
    };
    if climbed.sealed != head.root {
        return Some("its path does not climb to the signed root".into());
    }
    if climbed.root.totals != head.totals.measures() || climbed.root.mass != mass {
        return Some("its path reaches totals other than the head's".into());
    }
    if let Some(point) = item.points.iter().find(|p| !climbed.covers(**p)) {
        return Some(format!("it does not cover the point {point} drawn"));
    }
    None
}

/// Whether `bytes` are a sample (by its header) rather than a ledger.
pub fn is_sample(bytes: &[u8]) -> bool {
    let start = &bytes[..bytes.len().min(256)];
    std::str::from_utf8(start)
        .ok()
        .is_some_and(|s| s.contains("\"kind\": \"sample\""))
}

//! `konstruct._core.attest_*`: run records sealed, ledgers built, verified and sampled, for
//! `konstruct.analysis.attest`, which finds the files, computes the project's definitions' digests
//! now and writes what these return. Refusals are raised as the handshake's `HandshakeFailure`,
//! whose arguments are the kind and what to do about it.

use std::collections::HashMap;
use std::path::PathBuf;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use super::files::{self, MAX_LEDGER_BYTES};
use super::ledger::{self, Check, Head, Ledger};
use super::record::{self, Run};
use super::sample::{self, Selection};
use super::{Error, cents_text};
use crate::handshake::group::Deadline;
use crate::handshake::python::{fail, guarded};
use crate::handshake::{hex, unhex};

fn run_dict(py: Python<'_>, index: usize, run: &Run) -> PyResult<Py<PyDict>> {
    let d = PyDict::new(py);
    d.set_item("index", index)?;
    d.set_item("issued", &run.issued)?;
    d.set_item("kind", &run.kind)?;
    d.set_item("status", &run.status)?;
    d.set_item("receipt", &run.receipt)?;
    d.set_item("stated", run.stated)?;
    d.set_item("traced", run.traced)?;
    d.set_item("refused", run.refused)?;
    d.set_item("accepted", run.accepted)?;
    d.set_item("rejected", run.rejected)?;
    d.set_item("stake", cents_text(run.stake))?;
    d.set_item("capped", run.capped)?;
    let definitions = PyList::empty(py);
    for def in &run.definitions {
        let item = PyDict::new(py);
        item.set_item("name", &def.name)?;
        item.set_item("fact", &def.fact)?;
        item.set_item("digest", &def.digest)?;
        definitions.append(item)?;
    }
    d.set_item("definitions", definitions)?;
    Ok(d.unbind())
}

fn head_dict(py: Python<'_>, head: &Head) -> PyResult<Py<PyDict>> {
    let d = PyDict::new(py);
    d.set_item("created", &head.created)?;
    d.set_item("from", &head.from)?;
    d.set_item("to", &head.to)?;
    d.set_item("found", head.found)?;
    d.set_item("outside", head.outside)?;
    d.set_item("included", head.included)?;
    let excluded = PyList::empty(py);
    for e in &head.excluded {
        let item = PyDict::new(py);
        item.set_item("file", &e.file)?;
        item.set_item("sha256", &e.sha256)?;
        item.set_item("reason", &e.reason)?;
        excluded.append(item)?;
    }
    d.set_item("excluded", excluded)?;
    let t = &head.totals;
    let totals = PyDict::new(py);
    for (name, value) in [
        ("runs", t.runs),
        ("ask", t.ask),
        ("crew", t.crew),
        ("agent", t.agent),
        ("stated", t.stated),
        ("traced", t.traced),
        ("refused", t.refused),
        ("accepted", t.accepted),
        ("rejected", t.rejected),
        ("capped", t.capped),
    ] {
        totals.set_item(name, value)?;
    }
    totals.set_item("stake", cents_text(t.stake))?;
    d.set_item("totals", totals)?;
    let [traced, refused, rejected] = t.rates();
    let rates = PyDict::new(py);
    rates.set_item("traced", traced)?;
    rates.set_item("refused", refused)?;
    rates.set_item("rejected", rejected)?;
    d.set_item("rates", rates)?;
    d.set_item("drift_checked", head.drift_checked)?;
    d.set_item("unpinned", head.unpinned)?;
    d.set_item("drift", drift_list(py, &head.drift)?)?;
    d.set_item("leaves", head.leaves)?;
    d.set_item("root", hex(&head.root))?;
    Ok(d.unbind())
}

fn drift_list(py: Python<'_>, drift: &[ledger::Drifted]) -> PyResult<Py<PyList>> {
    let out = PyList::empty(py);
    for item in drift {
        let d = PyDict::new(py);
        d.set_item("run", item.run)?;
        d.set_item("definition", &item.definition)?;
        d.set_item("fact", &item.fact)?;
        d.set_item("then", &item.then)?;
        d.set_item("now", &item.now)?;
        out.append(d)?;
    }
    Ok(out.unbind())
}

fn checks_list(py: Python<'_>, checks: &[Check]) -> PyResult<Py<PyList>> {
    let out = PyList::empty(py);
    for check in checks {
        let d = PyDict::new(py);
        d.set_item("name", check.name)?;
        d.set_item("ok", check.ok)?;
        d.set_item("message", &check.message)?;
        out.append(d)?;
    }
    Ok(out.unbind())
}

fn paths(given: Vec<String>) -> Vec<PathBuf> {
    given.into_iter().map(PathBuf::from).collect()
}

fn pinned(key: Option<&str>) -> PyResult<Option<[u8; 32]>> {
    key.map(|k| {
        unhex(&k.to_ascii_lowercase(), 32, "the public key")
            .ok()
            .and_then(|b| <[u8; 32]>::try_from(b.as_slice()).ok())
            .ok_or_else(|| {
                fail(&Error::Input(
                    "a public key is 64 hexadecimal digits".into(),
                ))
            })
    })
    .transpose()
}

/// A run record of a run of `kind` issued at `issued`, around `body`, the receipt's JSON, with
/// every secret taken out of its text.
#[pyfunction]
pub fn attest_seal(kind: &str, issued: &str, body: &str) -> PyResult<String> {
    record::seal(kind, issued, body).map_err(|e| fail(&e))
}

/// Seals `body`, the receipt of a run of `kind` issued now, into a new run record in
/// `out_dir/runs/`, readable by its owner alone, and returns its path.
#[pyfunction]
pub fn attest_record(
    py: Python<'_>,
    out_dir: String,
    kind: String,
    body: String,
) -> PyResult<String> {
    let path = guarded(py, move || {
        let issued = super::time::now();
        let text = record::seal(&kind, &issued, &body)?;
        let mut tag = [0u8; 4];
        crate::handshake::random::fill(&mut tag)?;
        // Named by the time of issue, so a directory lists in time order; the tag keeps two runs
        // of one microsecond apart.
        let stamp: String = issued.chars().filter(char::is_ascii_alphanumeric).collect();
        let name = format!("{stamp}-{kind}-{}.json", hex(&tag));
        files::write_record(std::path::Path::new(&out_dir), &name, text.as_bytes())
    })?;
    Ok(path.to_string_lossy().into_owned())
}

/// The ledger of `start` to `end` over the run records in `paths`, made now: its head, its runs
/// and, with `seed`, its signed text and id.
#[pyfunction]
#[pyo3(signature = (paths, start, end, *, seed=None, facts=None, deadline=3600))]
pub fn attest_build(
    py: Python<'_>,
    paths: Vec<String>,
    start: String,
    end: String,
    seed: Option<Vec<u8>>,
    facts: Option<HashMap<String, String>>,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let given = self::paths(paths);
    let (head, runs, signed) = guarded(py, move || {
        // The time of making is taken before any file is read, so a record written while they
        // are read is issued after it and left out as late.
        let created = super::time::now();
        let deadline = Deadline::after(deadline);
        let (head, runs) =
            ledger::assemble(&given, &deadline, &start, &end, &created, facts.as_ref())?;
        match seed {
            Some(seed) => {
                let ledger = ledger::sign(head, runs, &seed)?;
                let text = ledger.to_text();
                Ok((
                    ledger.head.clone(),
                    ledger.runs.clone(),
                    Some((ledger, text)),
                ))
            }
            None => Ok((head, runs, None)),
        }
    })?;
    let d = PyDict::new(py);
    d.set_item("head", head_dict(py, &head)?)?;
    let list = PyList::empty(py);
    for (i, run) in runs.iter().enumerate() {
        list.append(run_dict(py, i, run)?)?;
    }
    d.set_item("runs", list)?;
    match signed {
        Some((ledger, text)) => {
            d.set_item("text", text)?;
            d.set_item("id", &ledger.id)?;
            d.set_item("public_key", hex(&ledger.signed.public))?;
        }
        None => {
            d.set_item("text", py.None())?;
            d.set_item("id", py.None())?;
            d.set_item("public_key", py.None())?;
        }
    }
    Ok(d.unbind())
}

enum Read {
    Ledger(Box<Ledger>),
    Sample(Box<sample::Sample>, Box<Head>),
}

/// The checks of a ledger or a sample at `path`: its form and, for a ledger, its counts, totals,
/// root, time of making, drift, id and signature, and with `receipts` each run's record and every
/// file found; for a sample, its head's id and signature, its draw, each run's measured part and
/// path and, with `seed` and `ledger`, that it was drawn with that seed from that ledger. With
/// `facts`, the drift of the definitions the runs cited, from then to now.
#[pyfunction]
#[pyo3(signature = (path, *, public_key=None, receipts=None, facts=None, seed=None, ledger=None, deadline=3600))]
#[allow(clippy::too_many_arguments)]
pub fn attest_verify(
    py: Python<'_>,
    path: String,
    public_key: Option<&str>,
    receipts: Option<Vec<String>>,
    facts: Option<HashMap<String, String>>,
    seed: Option<Vec<u8>>,
    ledger: Option<String>,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let pinned = pinned(public_key)?;
    let receipts = receipts.map(self::paths);
    let (kind, checks, read) = guarded(py, move || {
        let deadline = Deadline::after(deadline);
        // The ledger the sampler received, read as a ledger: its id is what a sample must name.
        let given = match &ledger {
            Some(file) => {
                let bytes = files::read(std::path::Path::new(file), MAX_LEDGER_BYTES, &deadline)?;
                Some(ledger::parse(&bytes)?.id)
            }
            None => None,
        };
        let bytes = files::read(std::path::Path::new(&path), MAX_LEDGER_BYTES, &deadline)?;
        let is_sample = sample::is_sample(&bytes);
        let kind = if is_sample { "sample" } else { "ledger" };
        let parsed = if is_sample {
            sample::parse(&bytes).map(|(s, h)| Read::Sample(Box::new(s), Box::new(h)))
        } else {
            ledger::parse(&bytes).map(|l| Read::Ledger(Box::new(l)))
        };
        let read = match parsed {
            Ok(read) => read,
            Err(e) => {
                let check = Check::new("form", false, e.to_string());
                return Ok((kind, vec![check], None));
            }
        };
        let mut checks = vec![Check::new(
            "form",
            true,
            format!("written exactly as Konstruct writes a {kind}"),
        )];
        match &read {
            Read::Ledger(ledger) => {
                checks.extend(ledger::structure_checks(ledger));
                checks.extend(ledger::signature_checks(
                    &ledger.head,
                    &ledger.id,
                    &ledger.signed,
                    pinned.as_ref(),
                ));
                if let Some(receipts) = &receipts {
                    checks.extend(ledger::receipt_checks(ledger, receipts, &deadline)?);
                }
            }
            Read::Sample(sample, head) => {
                let expected = sample::Expected {
                    seed: seed.as_deref(),
                    ledger: given.as_deref(),
                };
                checks.extend(sample::checks(sample, head, pinned.as_ref(), expected));
            }
        }
        Ok((kind, checks, Some(read)))
    })?;
    let d = PyDict::new(py);
    d.set_item("kind", kind)?;
    d.set_item("ok", checks.iter().all(|c| c.ok))?;
    d.set_item("checks", checks_list(py, &checks)?)?;
    d.set_item("pinned", pinned.is_some())?;
    match read {
        None => {
            for key in ["head", "id", "public_key", "runs", "drift_now"] {
                d.set_item(key, py.None())?;
            }
        }
        Some(read) => {
            let (head, id, public, runs): (&Head, &str, [u8; 32], Vec<(usize, &Run)>) = match &read
            {
                Read::Ledger(l) => (
                    &l.head,
                    &l.id,
                    l.signed.public,
                    l.runs.iter().enumerate().collect(),
                ),
                Read::Sample(s, h) => (
                    h,
                    &s.id,
                    s.signed.public,
                    s.items
                        .iter()
                        .map(|i| (usize::try_from(i.index).unwrap_or(usize::MAX), &i.run))
                        .collect(),
                ),
            };
            d.set_item("head", head_dict(py, head)?)?;
            d.set_item("id", id)?;
            d.set_item("public_key", hex(&public))?;
            let list = PyList::empty(py);
            for (index, run) in &runs {
                list.append(run_dict(py, *index, run)?)?;
            }
            d.set_item("runs", list)?;
            match &facts {
                Some(now) => {
                    // The drift now, of the runs this file holds, by their place in the ledger.
                    let mut drifted = Vec::new();
                    for (index, run) in &runs {
                        let (mut found, _) = ledger::drift(std::slice::from_ref(*run), now);
                        for item in &mut found {
                            item.run = *index as u64;
                        }
                        drifted.extend(found);
                    }
                    d.set_item("drift_now", drift_list(py, &drifted)?)?;
                }
                None => d.set_item("drift_now", py.None())?,
            }
        }
    }
    Ok(d.unbind())
}

/// A sample of the ledger at `path`, drawn by `selection` (`value` or `uniform`) from its root and
/// the sampler's `seed`, each run opened with its record's measured part from `receipts` and, with
/// `full`, its whole record.
#[pyfunction]
#[pyo3(signature = (path, receipts, *, selection, size, seed, full=false, deadline=3600))]
#[allow(clippy::too_many_arguments)]
pub fn attest_sample(
    py: Python<'_>,
    path: String,
    receipts: Vec<String>,
    selection: &str,
    size: u64,
    seed: Vec<u8>,
    full: bool,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let selection = Selection::parse(selection)
        .ok_or_else(|| fail(&Error::Input("a selection is value or uniform".into())))?;
    let receipts = self::paths(receipts);
    let (made, text) = guarded(py, move || {
        let deadline = Deadline::after(deadline);
        let bytes = files::read(std::path::Path::new(&path), MAX_LEDGER_BYTES, &deadline)?;
        let made = sample::make(&bytes, &receipts, &deadline, selection, size, &seed, full)?;
        let text = made.to_text();
        Ok((made, text))
    })?;
    let d = PyDict::new(py);
    d.set_item("text", text)?;
    d.set_item("id", &made.id)?;
    d.set_item("selection", made.selection.name())?;
    d.set_item("seed", hex(&made.seed))?;
    d.set_item("size", made.size)?;
    d.set_item("full", full)?;
    let items = PyList::empty(py);
    for item in &made.items {
        let run = run_dict(
            py,
            usize::try_from(item.index).unwrap_or(usize::MAX),
            &item.run,
        )?;
        let points: Vec<String> = item.points.iter().map(u128::to_string).collect();
        run.bind(py).set_item("points", points)?;
        items.append(run)?;
    }
    d.set_item("items", items)?;
    Ok(d.unbind())
}

/// The format's constants, for the surface's messages.
pub fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("ATTEST_FORMAT_VERSION", super::FORMAT_VERSION)?;
    module.add("ATTEST_MAX_RECORD_BYTES", files::MAX_RECORD_BYTES)?;
    module.add("ATTEST_MAX_SAMPLE", sample::MAX_SAMPLE)?;
    module.add("ATTEST_MIN_SEED", sample::MIN_SEED)?;
    Ok(())
}

//! `konstruct._core`'s functions for `konstruct assure`: JSON in and JSON out, so that the Python
//! side only computes the proofs, reads the rows and carries files. An audit file and the files it
//! names may be another party's, so every function runs behind `crate::proof::guarded`.

use std::collections::HashSet;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Map, Value as Json, json};

use super::{Error, journal, lines, mus, open, report};
use crate::proof::guarded;

fn failed(error: Error) -> PyErr {
    PyValueError::new_err(error.0)
}

fn parse(text: &str, what: &str) -> Result<Json, Error> {
    serde_json::from_str(text).map_err(|e| Error::new(format!("{what} is not JSON: {e}")))
}

fn object(text: &str, what: &str) -> Result<Map<String, Json>, Error> {
    match parse(text, what)? {
        Json::Object(map) => Ok(map),
        _ => Err(Error::new(format!("{what} is not a JSON object"))),
    }
}

/// The statement lines a request (JSON) asks for, or the standard ones, and the evidence
/// populations, as JSON.
#[pyfunction]
#[pyo3(signature = (request=None))]
pub(crate) fn assure_lines(request: Option<&str>) -> PyResult<String> {
    guarded(|| {
        let request = request.map(|r| parse(r, "the request")).transpose()?;
        Ok(
            json!({"lines": lines::requested(request.as_ref())?, "evidence": lines::evidence()})
                .to_string(),
        )
    })
    .map_err(failed)
}

/// The plan of a monetary unit sample, as JSON.
#[pyfunction]
pub(crate) fn assure_plan(
    population: f64,
    materiality: f64,
    expected: f64,
    confidence: f64,
) -> PyResult<String> {
    guarded(|| mus::plan(population, materiality, expected, confidence).map(|p| p.to_string()))
        .map_err(failed)
}

/// The population a proof's tree weighs, in the unit of its amounts.
#[pyfunction]
pub(crate) fn assure_population(proof: &str) -> PyResult<f64> {
    guarded(|| {
        let read = crate::proof::audit::read(proof)?;
        Ok(read.mass as f64 / 1e6)
    })
    .map_err(failed)
}

/// The proof request of a monetary unit sample of `size` items, from the commitment's root and
/// the auditor's `extra` bytes.
#[pyfunction]
pub(crate) fn assure_request(proof: &str, size: u64, extra: &[u8]) -> PyResult<String> {
    guarded(|| mus::request(proof, size, extra))
        .map(|request| serde_json::to_string_pretty(&request).expect("JSON") + "\n")
        .map_err(failed)
}

/// The openings of the leaves of a data file whose rows hold one of `values` in `column`, as
/// JSON, and the values no leaf holds.
#[pyfunction]
pub(crate) fn assure_open_where(
    py: Python<'_>,
    data: &[u8],
    column: &str,
    values: Vec<String>,
) -> PyResult<(String, Vec<String>)> {
    py.detach(|| {
        guarded(|| {
            let wanted: HashSet<String> = values.into_iter().collect();
            let (openings, missing) = open::open_where(data, column, &wanted)?;
            Ok((
                json!({"format": "konstruct-assure-openings", "openings": openings}).to_string(),
                missing,
            ))
        })
    })
    .map_err(failed)
}

/// The journal entry tests over the first row of each leaf of `data` (a proof's data file; none
/// when it is None, for the configuration alone), with the user's configuration
/// (JSON) merged over the defaults, and the references that have support: the configuration used
/// and what each test flagged, as JSON.
#[pyfunction]
#[pyo3(signature = (data, period_end, config=None, support=None))]
pub(crate) fn assure_journal(
    py: Python<'_>,
    data: Option<&[u8]>,
    period_end: &str,
    config: Option<&str>,
    support: Option<Vec<String>>,
) -> PyResult<String> {
    py.detach(|| {
        guarded(|| {
            let given = config.map(|c| parse(c, "the configuration")).transpose()?;
            let config = journal::config(given.as_ref(), period_end)?;
            let rows = data.map(open::first_rows).transpose()?.unwrap_or_default();
            let support: Option<HashSet<String>> = support.map(|s| s.into_iter().collect());
            let result = journal::run(&rows, &config, support.as_ref());
            Ok(json!({"config": config, "result": result}).to_string())
        })
    })
    .map_err(failed)
}

/// The text of `assure.json` from a manifest and the files it names (`{path: text}`), signed with
/// the 32-byte `seed` when one is given.
#[pyfunction]
#[pyo3(signature = (manifest, files, seed=None))]
pub(crate) fn assure_assemble(
    py: Python<'_>,
    manifest: &str,
    files: &str,
    seed: Option<&[u8]>,
) -> PyResult<String> {
    py.detach(|| {
        guarded(|| {
            report::assemble(
                &parse(manifest, "the manifest")?,
                &object(files, "the files")?,
                seed,
            )
        })
    })
    .map_err(failed)
}

/// The third party's report on an audit file, as JSON.
#[pyfunction]
#[pyo3(signature = (text, files, audits, expected_key=None, allow_unsigned=false, seed=None))]
pub(crate) fn assure_verify(
    py: Python<'_>,
    text: &str,
    files: &str,
    audits: &str,
    expected_key: Option<&str>,
    allow_unsigned: bool,
    seed: Option<Vec<u8>>,
) -> PyResult<String> {
    py.detach(|| {
        guarded(|| {
            Ok(report::verify(
                text,
                &object(files, "the files")?,
                &object(audits, "the audits")?,
                expected_key,
                seed.as_deref(),
                allow_unsigned,
            )
            .to_string())
        })
    })
    .map_err(failed)
}

/// The checks of an audit file's structure, id and signature alone, as JSON, so a reader can
/// refuse a file before reading anything it names.
#[pyfunction]
#[pyo3(signature = (text, expected_key=None, allow_unsigned=false))]
pub(crate) fn assure_identity(
    py: Python<'_>,
    text: &str,
    expected_key: Option<&str>,
    allow_unsigned: bool,
) -> PyResult<String> {
    py.detach(|| guarded(|| Ok(report::identity(text, expected_key, allow_unsigned).to_string())))
        .map_err(failed)
}

/// A JSON text in the canonical form the checker compares values by: keys in byte order, one
/// line, so the run decides what it records by the same equality the checker uses.
#[pyfunction]
pub(crate) fn assure_canonical(text: &str) -> PyResult<String> {
    parse(text, "the value")
        .map(|value| crate::proof::canonical(&value))
        .map_err(failed)
}

/// The digest an audit file records of a file it names.
#[pyfunction]
pub(crate) fn assure_digest(text: &str) -> String {
    report::file_digest(text)
}

/// The constants the Python side names: the request source that means the standard lines.
pub(crate) fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("ASSURE_STANDARD_REQUEST", report::STANDARD_REQUEST)
}

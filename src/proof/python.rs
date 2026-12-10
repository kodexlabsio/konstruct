//! `konstruct._core`'s functions for proofs: JSON in and JSON out, so that the Python side only
//! runs the query and carries files.
//!
//! The files these read are the other party's, so a hostile one must be an error, never a crash:
//! every function runs behind `guarded`, which turns a panic into the error it should have been.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::Value as Json;

use super::{Error, audit, commit, guarded, sample};

fn failed(error: Error) -> PyErr {
    PyValueError::new_err(error.0)
}

/// The report of a check that could not run: one failed check, as the checks fail.
pub(crate) fn refused(error: &Error) -> String {
    serde_json::json!({
        "ok": false,
        "checks": [{"name": "structure", "status": "fail", "message": error.0}],
    })
    .to_string()
}

/// The proof of `body` over `leaves` (JSON), as the proof's text and the holder's data file.
/// `blind` is the secret the leaves' salts come from, at least 16 random bytes the holder keeps.
/// `seed` is the 32-byte key to sign with, when the user supplied one. Raises ValueError when
/// a leaf does not bear out the proof, or the rows do not give the stated result.
#[pyfunction]
#[pyo3(signature = (body, leaves, blind, seed=None))]
pub(crate) fn proof_commit<'py>(
    py: Python<'py>,
    body: &str,
    leaves: &[u8],
    blind: &[u8],
    seed: Option<&[u8]>,
) -> PyResult<(String, Bound<'py, PyBytes>)> {
    let (proof, data) = py
        .detach(|| guarded(|| commit::commit(body, leaves, seed, blind)))
        .map_err(failed)?;
    Ok((proof, PyBytes::new(py, &data)))
}

/// The checks of a proof without data, as JSON. `derived` is what the composed formula gives
/// (`{"aggregates": [{"function", "share"}], "result", "predicates"}`) for the proof's own to be
/// compared with; `accept` names the categories of what an auditor cannot evaluate that this audit
/// passes by (`*` for all), never the result formula.
#[pyfunction]
#[pyo3(signature = (proof, expected_key=None, accept=Vec::new(), derived=None))]
pub(crate) fn proof_audit(
    py: Python<'_>,
    proof: &str,
    expected_key: Option<&str>,
    accept: Vec<String>,
    derived: Option<&str>,
) -> String {
    py.detach(|| {
        let derived: Option<Json> = match derived.map(serde_json::from_str).transpose() {
            Ok(derived) => derived,
            Err(error) => {
                return refused(&Error::new(format!(
                    "what was derived is not JSON: {error}"
                )));
            }
        };
        let options = audit::Options {
            expected_key,
            accept: &accept,
            derived: derived.as_ref(),
        };
        match guarded(|| Ok(audit::audit(proof, &options).to_string())) {
            Ok(report) => report,
            Err(error) => refused(&error),
        }
    })
}

/// A sample request for `proof`: `leaves` leaves chosen uniformly and `points` points of the
/// total, from the auditor's `seed`.
#[pyfunction]
pub(crate) fn proof_request(
    proof: &str,
    leaves: u64,
    points: u64,
    seed: &[u8],
) -> PyResult<String> {
    guarded(|| audit::request(proof, leaves, points, seed))
        .map(|request| serde_json::to_string_pretty(&request).expect("JSON") + "\n")
        .map_err(failed)
}

/// The holder's openings of a request, from the data file, and the leaves opened.
#[pyfunction]
pub(crate) fn proof_open(
    py: Python<'_>,
    request: &str,
    data: &[u8],
) -> PyResult<(String, Vec<u64>)> {
    py.detach(|| guarded(|| commit::open(request, data)))
        .map_err(failed)
}

/// The checks of openings against a proof and the request that asked for them, as JSON.
#[pyfunction]
#[pyo3(signature = (proof, request, openings, accept=Vec::new(), derived=None))]
pub(crate) fn proof_check_openings(
    py: Python<'_>,
    proof: &str,
    request: &str,
    openings: &str,
    accept: Vec<String>,
    derived: Option<&str>,
) -> String {
    py.detach(|| {
        let derived: Option<Json> = match derived.map(serde_json::from_str).transpose() {
            Ok(derived) => derived,
            Err(error) => {
                return refused(&Error::new(format!(
                    "what was derived is not JSON: {error}"
                )));
            }
        };
        let options = audit::Options {
            expected_key: None,
            accept: &accept,
            derived: derived.as_ref(),
        };
        match guarded(|| Ok(audit::check_openings(proof, request, openings, &options).to_string()))
        {
            Ok(report) => report,
            Err(error) => refused(&error),
        }
    })
}

/// The chance that a sample of `sample` of `leaves` leaves holds none of `bad` bad ones.
#[pyfunction]
pub(crate) fn proof_miss_probability(leaves: u64, bad: u64, sample: u64) -> f64 {
    sample::miss_probability(leaves, bad, sample)
}

/// The smallest sample that finds one of `bad` bad leaves with at least `confidence`.
#[pyfunction]
pub(crate) fn proof_sample_size(leaves: u64, bad: u64, confidence: f64) -> PyResult<Option<u64>> {
    guarded(|| sample::sample_size(leaves, bad, confidence)).map_err(failed)
}

/// A signing key's seed from its hexadecimal text.
#[pyfunction]
pub(crate) fn proof_seed<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyBytes>> {
    commit::seed_from_hex(text)
        .map(|seed| PyBytes::new(py, &seed))
        .map_err(failed)
}

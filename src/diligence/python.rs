//! `konstruct._core`'s functions for diligence packs: JSON in and JSON out, so that the Python
//! side only computes the proofs and carries files. A pack and its proofs are the other party's,
//! so every function runs behind `crate::proof::guarded`: a hostile file is an error, not a crash.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Map, Value as Json};

use super::{Error, bind, catalogue, check, deviation, pack};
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

/// The KPIs a request (JSON) asks for, or every standard KPI without one, as JSON.
#[pyfunction]
#[pyo3(signature = (request=None))]
pub(crate) fn diligence_requested(request: Option<&str>) -> PyResult<String> {
    guarded(|| {
        let request = request.map(|r| parse(r, "the request")).transpose()?;
        Ok(Json::Array(catalogue::requested(request.as_ref())?).to_string())
    })
    .map_err(failed)
}

/// The binding (JSON) of a KPI's roles to `columns` and the kinds of a charge to `values`.
#[pyfunction]
pub(crate) fn diligence_bind(kpi: &str, columns: &str, values: &str) -> PyResult<String> {
    guarded(|| {
        let kpi = parse(kpi, "the KPI")?;
        let columns = match parse(columns, "the columns")? {
            Json::Array(items) => items,
            _ => return Err(Error::new("the columns are a list")),
        };
        Ok(bind::bind(&kpi, &columns, &object(values, "the values")?).to_string())
    })
    .map_err(failed)
}

/// Each scenario of a KPI run through a proof's formula with a binding, as JSON.
#[pyfunction]
pub(crate) fn diligence_deviations(kpi: &str, binding: &str, proof: &str) -> PyResult<String> {
    guarded(|| {
        Ok(deviation::deviations(
            &parse(kpi, "the KPI")?,
            &parse(binding, "the binding")?,
            &parse(proof, "the proof")?,
        )
        .to_string())
    })
    .map_err(failed)
}

/// The text of `pack.json` from a manifest and the proofs it names (`{path: text}`), signed with
/// the 32-byte `seed` when one is given.
#[pyfunction]
#[pyo3(signature = (manifest, proofs, seed=None))]
pub(crate) fn diligence_assemble(
    py: Python<'_>,
    manifest: &str,
    proofs: &str,
    seed: Option<&[u8]>,
) -> PyResult<String> {
    py.detach(|| {
        guarded(|| {
            pack::assemble(
                &parse(manifest, "the manifest")?,
                &object(proofs, "the proofs")?,
                seed,
            )
        })
    })
    .map_err(failed)
}

/// The counterparty's report on a pack, as JSON: the pack's text, each proof's text by its path
/// (`{path: text}`), each proof's audit report by its path, the public key the pack must be
/// signed by, and whether an unsigned pack is checked at all.
#[pyfunction]
#[pyo3(signature = (pack, proofs, audits, expected_key=None, allow_unsigned=false))]
pub(crate) fn diligence_verify(
    py: Python<'_>,
    pack: &str,
    proofs: &str,
    audits: &str,
    expected_key: Option<&str>,
    allow_unsigned: bool,
) -> PyResult<String> {
    py.detach(|| {
        guarded(|| {
            Ok(check::verify(
                pack,
                &object(proofs, "the proofs")?,
                &object(audits, "the audits")?,
                expected_key,
                allow_unsigned,
            )
            .to_string())
        })
    })
    .map_err(failed)
}

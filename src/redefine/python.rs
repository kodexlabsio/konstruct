//! The functions of `konstruct._core` that `konstruct.analysis.redefine` calls. Each takes and
//! gives JSON text, so the module's records stay Rust's.

use std::collections::BTreeMap;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Value, json};

use super::find::{By, Candidate, Class, Reference, classify};
use super::plan::{Edit, apply};
use super::{certificate, dax, lookml, pystr, sql};

fn parse(text: &str) -> PyResult<Value> {
    serde_json::from_str(text).map_err(|e| PyValueError::new_err(e.to_string()))
}

fn string(value: &Value, key: &str) -> String {
    value
        .get(key)
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string()
}

fn strings(value: &Value, key: &str) -> Vec<String> {
    value
        .get(key)
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

/// The sites in `text`, read as `kind`: `sql`, `python` (the SQL in its string literals) or
/// `lookml` (the `sql:` of its fields). JSON: a list of sites with byte offsets.
#[pyfunction]
pub fn redefine_sites(kind: &str, text: &str) -> PyResult<String> {
    let found = match kind {
        "sql" => sql::sites(text),
        "python" => pystr::sites(text),
        "lookml" => lookml::sites(text),
        "dax" => dax::sites(text),
        other => return Err(PyValueError::new_err(format!("no sites in {other:?}"))),
    };
    Ok(Value::Array(found.iter().map(super::Site::to_json).collect()).to_string())
}

/// Applies edits (a JSON list of `path`, `start`, `end`, `old`, `new`) to files (a JSON object of
/// path to text). JSON: the new text of each changed file and the unified diff; a `ValueError`
/// when an edit is not exactly what it says.
#[pyfunction]
pub fn redefine_apply(files: &str, edits: &str) -> PyResult<String> {
    let files: BTreeMap<String, String> = parse(files)?
        .as_object()
        .ok_or_else(|| PyValueError::new_err("files are an object"))?
        .iter()
        .map(|(k, v)| (k.clone(), v.as_str().unwrap_or("").to_string()))
        .collect();
    let edits: Vec<Edit> = parse(edits)?
        .as_array()
        .ok_or_else(|| PyValueError::new_err("edits are a list"))?
        .iter()
        .map(|e| Edit {
            path: string(e, "path"),
            start: e.get("start").and_then(Value::as_u64).unwrap_or(0) as usize,
            end: e.get("end").and_then(Value::as_u64).unwrap_or(0) as usize,
            old: string(e, "old"),
            new: string(e, "new"),
        })
        .collect();
    let applied = apply(&files, &edits).map_err(|e| PyValueError::new_err(e.to_string()))?;
    Ok(json!({"files": applied.files, "diff": applied.diff}).to_string())
}

/// What each candidate is to a term (see [`classify`]). JSON: a list of
/// `{id, class, by, renamed}` in the order of the candidates.
#[pyfunction]
pub fn redefine_classify(reference: &str, candidates: &str) -> PyResult<String> {
    let reference = parse(reference)?;
    let reference = Reference {
        fingerprint: string(&reference, "fingerprint"),
        relation: string(&reference, "relation"),
        predicates: strings(&reference, "predicates"),
        names: strings(&reference, "names"),
    };
    let candidates = parse(candidates)?;
    let out: Vec<Value> = candidates
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default()
        .iter()
        .map(|c| {
            let candidate = Candidate {
                id: string(c, "id"),
                name: string(c, "name"),
                fingerprint: string(c, "fingerprint"),
                relation: string(c, "relation"),
                bound: c.get("bound").and_then(Value::as_bool).unwrap_or(false),
                predicates: strings(c, "predicates"),
            };
            let class = classify(&reference, &candidate);
            let (name, by, renamed) = match class {
                Class::Implementation { by, renamed } => ("implementation", Some(by), renamed),
                Class::BoundDiffers => ("bound_differs", Some(By::Binding), false),
                Class::Similar => ("similar", None, false),
                Class::Unrelated => ("unrelated", None, false),
            };
            json!({"id": candidate.id, "class": name, "by": by.map(By::as_str), "renamed": renamed})
        })
        .collect();
    Ok(Value::Array(out).to_string())
}

/// The certificate for the facts of a redefinition, as JSON.
#[pyfunction]
pub fn redefine_certificate(facts: &str) -> PyResult<String> {
    Ok(certificate::build(&parse(facts)?).to_string())
}

/// A certificate (as [`redefine_certificate`] gives it) as text.
#[pyfunction]
pub fn redefine_render(certificate: &str) -> PyResult<String> {
    Ok(certificate::render(&parse(certificate)?))
}

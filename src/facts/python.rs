//! The functions of `konstruct._core` that make and compare a world's facts; the module
//! `konstruct.semantics.world_facts` holds the records and calls these.

use pyo3::exceptions::{PyKeyError, PyTypeError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

use super::text;
use super::{compact, diff};
use crate::keys;
use crate::python::{key, string};

pub use super::formulas::Formulas;

/// `text` as Python writes it with `encode('utf-8', 'surrogatepass')`.
fn generalized(text: &Bound<'_, PyString>) -> PyResult<Vec<u8>> {
    Ok(keys::to_generalized_utf8(&key(text)?).into_owned())
}

/// The id a world holds a condition under: the same text has the same id in every world.
#[pyfunction]
pub fn condition_id(text: &Bound<'_, PyString>) -> PyResult<String> {
    condition_key(text)
}

/// `text` (`WHERE: ...`), or, past the longest a world holds in full, its clause and the digest of
/// its text, as `KONSTRUCT_DIGEST('<digest>')` (the name `konstruct.core.sql.DIGEST` gives).
pub(super) fn bounded_text<'py>(text: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    let py = text.py();
    let bytes = generalized(text)?;
    if !text::is_long(&bytes) {
        return Ok(text.clone());
    }
    let name: String = py
        .import("konstruct.core.sql")?
        .getattr("DIGEST")?
        .extract()?;
    let bounded = text::bounded(&bytes, &name).expect("a long condition");
    let held = keys::from_generalized_utf8(&bounded)
        .ok_or_else(|| PyTypeError::new_err("a condition is text"))?;
    string(py, &held)
}

/// The id a world holds `text` under (see [`condition_id`]).
pub(super) fn condition_key(text: &Bound<'_, PyString>) -> PyResult<String> {
    Ok(text::condition_id(&generalized(text)?))
}

/// `text` (`WHERE: ...`), or, past the longest a world holds in full, its clause and the digest of
/// its text.
#[pyfunction]
pub fn bounded_condition<'py>(text: &Bound<'py, PyString>) -> PyResult<Bound<'py, PyString>> {
    bounded_text(text)
}

/// Evidence by its kind, without the file and line it was found in, and without the count of
/// lineage edges on the way that `konstruct verify` confirmed, each kind once, in the order found.
#[pyfunction]
pub fn world_evidence<'py>(
    py: Python<'py>,
    items: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let mut seen = std::collections::HashSet::new();
    let mut found = Vec::new();
    for item in items.try_iter()? {
        let item = item?;
        let item = item
            .cast::<PyString>()
            .map_err(|_| PyTypeError::new_err("evidence is text"))?;
        let Some(kept) = text::evidence(&key(item)?) else {
            continue;
        };
        if seen.insert(kept.clone()) {
            found.push(string(py, &kept)?);
        }
    }
    Ok(found)
}

/// Keys for the metrics that share `name`, made from what each is, so the same metrics get the
/// same keys whatever order they are found in: the name alone for one, then with its source, then
/// with its entity and columns too, then with all its facts.
#[pyfunction]
pub fn unique_keys(
    py: Python<'_>,
    name: &Bound<'_, PyString>,
    metrics: &Bound<'_, PyList>,
) -> PyResult<Vec<String>> {
    let name = name.to_str()?;
    let facts: Vec<Bound<'_, PyDict>> = metrics
        .iter()
        .map(|m| m.cast_into::<PyDict>().map_err(PyErr::from))
        .collect::<PyResult<_>>()?;
    fn get<'py>(m: &Bound<'py, PyDict>, field: &str) -> PyResult<Bound<'py, PyAny>> {
        m.get_item(field)?
            .ok_or_else(|| PyKeyError::new_err(field.to_owned()))
    }
    type Level<'a> = &'a dyn Fn(&Bound<'_, PyDict>) -> PyResult<String>;
    let levels: [Level<'_>; 4] = [
        &|_| Ok(name.to_owned()),
        &|m| Ok(format!("{name} ({})", get(m, "source")?.str()?)),
        &|m| {
            let entity = get(m, "entity")?;
            let entity = if entity.is_truthy()? {
                entity.str()?.to_string()
            } else {
                "no entity".to_owned()
            };
            let mut columns = Vec::new();
            for column in get(m, "columns")?.try_iter()? {
                columns.push(column?.cast_into::<PyString>()?.to_string());
            }
            Ok(format!(
                "{name} ({}: {entity}; {})",
                get(m, "source")?.str()?,
                columns.join(", ")
            ))
        },
        &|m| {
            let json = compact::dumps(m.as_any(), true)?;
            Ok(format!("{name} {}", String::from_utf8_lossy(&json)))
        },
    ];
    let mut keys = Vec::new();
    for level in levels {
        keys = facts.iter().map(level).collect::<PyResult<Vec<_>>>()?;
        let unique: std::collections::HashSet<&String> = keys.iter().collect();
        if unique.len() == keys.len() {
            return Ok(keys);
        }
    }
    let _ = py;
    // The same facts twice over.
    Ok(keys
        .into_iter()
        .enumerate()
        .map(|(at, key)| format!("{key} #{at}"))
        .collect())
}

/// A metric's `facts` with its `rows`, and each column's, as the conditions' texts, not their ids.
#[pyfunction]
pub fn world_resolved<'py>(
    facts: &Bound<'py, PyDict>,
    conditions: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    diff::resolved(facts, conditions)
}

/// What changed from world `a` to world `b`, by kind and then by name, as rows of `(kind, name,
/// status, before, after, fields, renamed_from)`.
#[pyfunction]
pub fn world_diff<'py>(
    a: &Bound<'py, PyAny>,
    b: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyTuple>>> {
    diff::world_diff(a, b)
}

/// The world of `graph` as the dicts of `World`: its ontology's entities and relationships, each
/// entity's properties with the digest of their composed formulas, and every metric, proposals
/// included, with the conditions on its rows, its trust and its approvals. `root` is the project
/// the graph was built from, whose files the conditions' composition may read.
///
/// A property's formula is compared by its digest, and its text composed only where it will be
/// worded: where the digest differs from the `previous` world's, or with no previous world, for
/// every column unless `every` is false.
#[pyfunction]
#[pyo3(signature = (graph, ontology=None, root=None, previous=None, formulas=None, every=true))]
pub fn world_of<'py>(
    graph: &Bound<'py, crate::model::Graph>,
    ontology: Option<Bound<'py, PyAny>>,
    root: Option<Bound<'py, PyAny>>,
    previous: Option<Bound<'py, PyAny>>,
    formulas: Option<Bound<'py, Formulas>>,
    every: bool,
) -> PyResult<Bound<'py, PyDict>> {
    super::world::world_of(graph, ontology, root, previous, formulas, every)
}

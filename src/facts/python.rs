//! The functions of `konstruct._core` that make and compare a world's facts; the module
//! `konstruct.semantics.world_facts` holds the records and calls these.

use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};

use super::diff;
use super::text;
use crate::keys;
use crate::python::{key, string};
use crate::write::encode::compact;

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

/// `str(value)` as a key of the indexes, which keeps a lone surrogate.
fn text_of(value: &Bound<'_, PyAny>) -> PyResult<String> {
    Ok(key(&value.str()?)?.into_owned())
}

/// Keys for the metrics that share `name`, made from what each is, so the same metrics get the
/// same keys whatever order they are found in: the name alone for one, then with its source, then
/// with its entity and columns too, then with all its facts.
#[pyfunction]
pub fn unique_keys<'py>(
    py: Python<'py>,
    name: &Bound<'py, PyString>,
    metrics: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyString>>> {
    let name = key(name)?.into_owned();
    let facts: Vec<Bound<'py, PyAny>> = metrics.try_iter()?.collect::<PyResult<_>>()?;
    type Level<'a, 'py> = &'a dyn Fn(&Bound<'py, PyAny>) -> PyResult<String>;
    let levels: [Level<'_, 'py>; 4] = [
        &|_| Ok(name.clone()),
        &|m| Ok(format!("{name} ({})", text_of(&m.get_item("source")?)?)),
        &|m| {
            let entity = m.get_item("entity")?;
            let entity = if entity.is_truthy()? {
                text_of(&entity)?
            } else {
                "no entity".to_owned()
            };
            let mut columns = Vec::new();
            for column in m.get_item("columns")?.try_iter()? {
                columns.push(key(&column?.cast_into::<PyString>()?)?.into_owned());
            }
            Ok(format!(
                "{name} ({}: {entity}; {})",
                text_of(&m.get_item("source")?)?,
                columns.join(", ")
            ))
        },
        &|m| {
            let json = String::from_utf8(compact(m, true)?)
                .map_err(|_| PyTypeError::new_err("str is not valid UTF-8"))?;
            Ok(format!("{name} {}", keys::from_str(&json)))
        },
    ];
    let mut found = Vec::new();
    for level in levels {
        found = facts.iter().map(level).collect::<PyResult<Vec<_>>>()?;
        let unique: std::collections::HashSet<&String> = found.iter().collect();
        if unique.len() == found.len() {
            return found.iter().map(|k| string(py, k)).collect();
        }
    }
    // The same facts twice over.
    found
        .iter()
        .enumerate()
        .map(|(at, key)| string(py, &format!("{key} #{at}")))
        .collect()
}

/// A metric's `facts` with its `rows`, and each column's, as the conditions' texts, not their ids.
#[pyfunction]
pub fn world_resolved<'py>(
    facts: &Bound<'py, PyAny>,
    conditions: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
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

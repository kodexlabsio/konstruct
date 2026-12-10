//! `konstruct._core.answers_refusal`, `answers_yaml_refusal` and `answers_origins`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use super::Purpose;

/// Why a path of the project may not be read or written for `purpose` (`data`, `source` or
/// `edit`), or None.
#[pyfunction]
pub fn answers_refusal(path: &str, purpose: &str) -> PyResult<Option<String>> {
    let purpose = Purpose::parse(purpose)
        .ok_or_else(|| PyValueError::new_err(format!("{purpose:?} is not a purpose")))?;
    Ok(super::refusal(path, purpose))
}

/// Why a YAML file with these top-level keys may not be written by an edit, or None.
#[pyfunction]
pub fn answers_yaml_refusal(path: &str, keys: Vec<String>) -> Option<String> {
    super::yaml_refusal(path, &keys)
}

/// The origin of each column of a result, `data`, `chosen` or `constant`, from the JSON of its
/// expression trees (a list of trees, as [`super::origin`] reads them).
#[pyfunction]
pub fn answers_origins(py: Python<'_>, trees: &str) -> PyResult<Vec<&'static str>> {
    py.detach(|| {
        let parsed: serde_json::Value =
            serde_json::from_str(trees).map_err(|e| format!("the trees are not JSON: {e}"))?;
        parsed
            .as_array()
            .ok_or_else(|| "the trees are not a list".to_string())?
            .iter()
            .map(|tree| super::origin(tree).map(super::Origin::as_str))
            .collect::<Result<Vec<_>, String>>()
    })
    .map_err(PyValueError::new_err)
}

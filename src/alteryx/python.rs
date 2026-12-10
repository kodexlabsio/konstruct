//! `konstruct._core.alteryx_read`, which `konstruct.inputs.alteryx` names.

use std::collections::HashMap;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// A workflow, macro or app as the JSON of a [`super::Flow`]; `macros` holds the text of each
/// macro file by its lower-case file name. Raises `ValueError` for a file that is refused.
#[pyfunction]
pub fn alteryx_read(
    py: Python<'_>,
    name: &str,
    text: &str,
    macros: HashMap<String, String>,
) -> PyResult<String> {
    let flow = py
        .detach(|| super::read(name, text, &macros))
        .map_err(PyValueError::new_err)?;
    serde_json::to_string(&flow).map_err(|e| PyValueError::new_err(e.to_string()))
}

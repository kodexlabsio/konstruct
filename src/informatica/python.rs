//! `konstruct._core.informatica_read`, which `konstruct.inputs.informatica` names.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// An export as the JSON of an [`super::Export`]. Raises `ValueError` for a file that is refused.
#[pyfunction]
pub fn informatica_read(py: Python<'_>, name: &str, text: &str) -> PyResult<String> {
    let export = py
        .detach(|| super::read(name, text))
        .map_err(PyValueError::new_err)?;
    serde_json::to_string(&export).map_err(|e| PyValueError::new_err(e.to_string()))
}

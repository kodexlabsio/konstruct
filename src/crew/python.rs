//! `konstruct._core.crew_redact`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// `text` with every secret replaced, and how many were.
#[pyfunction]
pub fn crew_redact(py: Python<'_>, text: &str) -> PyResult<(String, usize)> {
    py.detach(|| super::redact(text))
        .map_err(PyValueError::new_err)
}

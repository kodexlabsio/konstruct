//! `konstruct.inputs.ssis`: the reader's functions.

use pyo3::prelude::*;

/// What SSIS files hold, as the JSON of a plan. `files` are `(path, text)`.
#[pyfunction]
pub fn ssis_read(py: Python<'_>, files: Vec<(String, String)>) -> String {
    py.detach(|| super::read(&files).to_json())
}

/// Whether a file at `path` is one the reader takes.
#[pyfunction]
pub fn ssis_is_ssis_file(path: &str) -> bool {
    super::is_ssis_file(path)
}

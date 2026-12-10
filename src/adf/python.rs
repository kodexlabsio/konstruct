//! `konstruct.inputs.adf`: the reader's functions.

use pyo3::prelude::*;

/// What Azure Data Factory, Synapse and Fabric files hold, as the JSON of a plan (pipelines of
/// tasks, the tables they write and the lineage of their columns). `files` are `(path, text)`.
#[pyfunction]
pub fn adf_read(py: Python<'_>, files: Vec<(String, String)>) -> String {
    py.detach(|| super::read(&files).to_json())
}

/// Whether a file at `path` is one the reader takes.
#[pyfunction]
pub fn adf_is_factory_file(path: &str) -> bool {
    super::is_factory_file(path)
}

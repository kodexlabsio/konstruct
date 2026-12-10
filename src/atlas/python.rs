//! `konstruct._core.atlas_key` and `atlas_benchmark`; `konstruct.analysis.atlas` calls them.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use super::{Atlas, benchmark, concept};

/// The key a metric's name is a concept of the atlas by.
#[pyfunction]
pub fn atlas_key(name: &str) -> String {
    concept::key(name)
}

/// The benchmark, as JSON, of `request` (JSON) against the atlas in `atlas` (JSON, gzipped or
/// not); raises ValueError when either cannot be read.
#[pyfunction]
pub fn atlas_benchmark(py: Python<'_>, atlas: &[u8], request: &str) -> PyResult<String> {
    let request: serde_json::Value = serde_json::from_str(request)
        .map_err(|e| PyValueError::new_err(format!("the request is not JSON: {e}")))?;
    py.detach(|| {
        let atlas = Atlas::read(atlas).map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(benchmark(&atlas, &request).to_string())
    })
}

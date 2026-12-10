//! `konstruct._core.TwinPlan`, `TwinData`, `twin_solve` and `twin_noise`.

use std::cell::RefCell;
use std::path::Path;
use std::sync::Arc;

use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;

use super::check;
use super::generate::{self, Twin};
use super::plan::{ParamKind, Plan};
use super::solve::{self, Settings};
use super::write;

/// A plan read from its JSON: what a twin holds, and the parameters that shape it.
#[pyclass(module = "konstruct._core", frozen)]
pub struct TwinPlan {
    plan: Arc<Plan>,
}

#[pymethods]
impl TwinPlan {
    #[new]
    fn new(plan: &str) -> PyResult<Self> {
        Plan::from_json(plan)
            .map(|p| TwinPlan { plan: Arc::new(p) })
            .map_err(PyValueError::new_err)
    }

    /// Each table's name and its rows at parameter 1.
    fn tables(&self) -> Vec<(String, u64)> {
        self.plan
            .tables
            .iter()
            .map(|t| (t.name.clone(), t.rows))
            .collect()
    }

    /// Each parameter: its name, its kind (`rows`, `shift` or `weight`), the table it acts on
    /// (by position), and its lowest and highest value. Every parameter starts at 1.
    fn params(&self) -> Vec<(String, &'static str, usize, f64, f64)> {
        self.plan
            .params()
            .into_iter()
            .map(|p| {
                let (kind, table) = match p.kind {
                    ParamKind::Rows { table } => ("rows", table),
                    ParamKind::Shift { table, .. } => ("shift", table),
                    ParamKind::Weight { table, .. } => ("weight", table),
                };
                (p.name, kind, table, p.low, p.high)
            })
            .collect()
    }

    /// The rows each table has at `theta`, with a pilot's `scale`.
    #[pyo3(signature = (theta, scale = 1.0))]
    fn row_counts(&self, theta: Vec<f64>, scale: f64) -> PyResult<Vec<u64>> {
        generate::row_counts(&self.plan, &theta, scale).map_err(PyValueError::new_err)
    }

    /// Draw the twin at `theta`.
    #[pyo3(signature = (theta, scale = 1.0))]
    fn generate(&self, py: Python<'_>, theta: Vec<f64>, scale: f64) -> PyResult<TwinData> {
        let plan = Arc::clone(&self.plan);
        let twin = py
            .detach(|| generate::generate(&plan, &theta, scale))
            .map_err(PyValueError::new_err)?;
        Ok(TwinData { plan, twin })
    }
}

/// A drawn twin, held in memory until it is written.
#[pyclass(module = "konstruct._core")]
pub struct TwinData {
    pub(crate) plan: Arc<Plan>,
    pub(crate) twin: Twin,
}

#[pymethods]
impl TwinData {
    /// Each table's name and row count.
    fn rows(&self) -> Vec<(String, u64)> {
        self.twin
            .tables
            .iter()
            .map(|t| (t.name.clone(), t.rows))
            .collect()
    }

    /// The name and DuckDB type of each column of table number `table`.
    fn columns(&self, table: usize) -> PyResult<Vec<(String, String)>> {
        let drawn = self
            .twin
            .tables
            .get(table)
            .ok_or_else(|| PyValueError::new_err("no such table"))?;
        Ok(drawn
            .columns
            .iter()
            .map(|c| (c.name.clone(), c.sql_type()))
            .collect())
    }

    /// Every check of the plan, run on the drawn columns: kind, table, column, what it asks and
    /// the number of rows that break it.
    fn check(&self, py: Python<'_>) -> Vec<(String, String, Option<String>, String, u64)> {
        py.detach(|| check::check(&self.plan, &self.twin))
            .into_iter()
            .map(|c| {
                (
                    c.kind.to_string(),
                    c.table,
                    c.column,
                    c.detail,
                    c.violations,
                )
            })
            .collect()
    }

    /// Write each table into `directory` as `<n>.csv`, n being its position, and return the paths.
    fn write_csv(&self, py: Python<'_>, directory: &str) -> PyResult<Vec<String>> {
        let paths = py
            .detach(|| write::write_all(&self.twin, Path::new(directory)))
            .map_err(|e| PyOSError::new_err(e.to_string()))?;
        Ok(paths
            .into_iter()
            .map(|p| p.to_string_lossy().into_owned())
            .collect())
    }
}

/// The result of [`twin_solve`]: the parameters, the values they give, the relative error of
/// each against its target, the iterations and evaluations used, and whether every target is
/// within the tolerance.
type Solved = (Vec<f64>, Vec<f64>, Vec<f64>, usize, usize, bool);

/// Find the parameters within `bounds` (the lowest and the highest of each), starting from `theta`, for which `oracle(theta)`
/// (a list of one value per target) hits `targets`.
#[pyfunction]
// A Python call with keyword options, each of which is its own argument there.
#[allow(clippy::too_many_arguments)]
#[pyo3(signature = (oracle, theta, bounds, targets, tolerance = 0.002, max_iterations = 12, stiffness = None))]
pub(crate) fn twin_solve(
    py: Python<'_>,
    oracle: Py<PyAny>,
    theta: Vec<f64>,
    bounds: (Vec<f64>, Vec<f64>),
    targets: Vec<f64>,
    tolerance: f64,
    max_iterations: usize,
    stiffness: Option<Vec<f64>>,
) -> PyResult<Solved> {
    let failure: RefCell<Option<PyErr>> = RefCell::new(None);
    let settings = Settings {
        tolerance,
        max_iterations,
        stiffness: stiffness.unwrap_or_default(),
        ..Settings::default()
    };
    let result = solve::solve(
        |theta| {
            oracle
                .call1(py, (theta.to_vec(),))
                .and_then(|value| value.extract::<Vec<f64>>(py))
                .map_err(|error| {
                    *failure.borrow_mut() = Some(error);
                    "the oracle failed".to_string()
                })
        },
        &theta,
        &bounds.0,
        &bounds.1,
        &targets,
        &settings,
    );
    if let Some(error) = failure.into_inner() {
        return Err(error);
    }
    let s = result.map_err(PyValueError::new_err)?;
    Ok((
        s.theta,
        s.values,
        s.errors,
        s.iterations,
        s.evaluations,
        s.converged,
    ))
}

/// Add Laplace noise of scale `scales[i]` to `values[i]`, reproducibly from `seed`.
#[pyfunction]
pub(crate) fn twin_noise(values: Vec<f64>, scales: Vec<f64>, seed: u64) -> PyResult<Vec<f64>> {
    if values.len() != scales.len() {
        return Err(PyValueError::new_err("values and scales differ in number"));
    }
    if scales.iter().any(|s| !s.is_finite() || *s < 0.0) {
        return Err(PyValueError::new_err(
            "a scale is not a number of at least 0",
        ));
    }
    Ok(super::noisy(&values, &scales, seed))
}

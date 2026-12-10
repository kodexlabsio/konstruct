//! `konstruct._core.simulate_parse`, `simulate_apply` and `simulate_compare`.

use std::sync::Arc;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Value, json};

use super::apply::{Limits, Target, apply};
use super::grammar::parse;
use super::stats::{Comparison, Interval, compare_runs};
use crate::twin::python::TwinData;

/// The statements of an intervention, as a JSON list; raises `ValueError` for text that is not
/// the grammar, saying what and where.
#[pyfunction]
pub(crate) fn simulate_parse(text: &str) -> PyResult<String> {
    let statements = parse(text).map_err(PyValueError::new_err)?;
    Ok(Value::Array(statements.iter().map(|s| s.to_json()).collect()).to_string())
}

/// Apply the intervention `text` to a copy of `data`, with `targets` (a JSON list with the table
/// and the column each statement names, resolved against the twin's plan) and `seed`, which
/// orders the rows a share is taken from. No statement may leave the twin with more than `max_rows`
/// rows or `max_cells` values in all. Returns the changed twin and a JSON report.
#[pyfunction]
pub(crate) fn simulate_apply(
    py: Python<'_>,
    data: &TwinData,
    text: &str,
    targets: &str,
    seed: u64,
    max_rows: u64,
    max_cells: u64,
) -> PyResult<(TwinData, String)> {
    let statements = parse(text).map_err(PyValueError::new_err)?;
    let listed: Vec<Value> = serde_json::from_str(targets)
        .map_err(|e| PyValueError::new_err(format!("the targets are not JSON: {e}")))?;
    let targets: Vec<Target> = listed
        .iter()
        .map(|v| {
            Ok(Target {
                table: v
                    .get("table")
                    .and_then(Value::as_str)
                    .ok_or("a target has no table")?
                    .to_string(),
                column: v.get("column").and_then(Value::as_str).map(str::to_string),
            })
        })
        .collect::<Result<_, &str>>()
        .map_err(|e| PyValueError::new_err(e.to_string()))?;
    let plan = Arc::clone(&data.plan);
    let mut twin = data.twin.clone();
    let report = py
        .detach(|| {
            let limits = Limits {
                rows: max_rows,
                cells: max_cells,
            };
            apply(&plan, &mut twin, seed, &statements, &targets, &limits)
        })
        .map_err(PyValueError::new_err)?;
    Ok((TwinData { plan, twin }, report.to_json().to_string()))
}

fn interval_json(i: &Interval) -> Value {
    json!({"mean": i.mean, "low": i.low, "high": i.high})
}

fn comparison_json(c: &Comparison) -> Value {
    json!({
        "runs": c.runs,
        "baseline": c.baseline.as_ref().map(interval_json),
        "simulated": c.simulated.as_ref().map(interval_json),
        "change": c.change.as_ref().map(interval_json),
        "relative": c.relative.as_ref().map(interval_json),
        "moved": c.moved,
        "significant": c.significant,
        "vanished": c.vanished,
        "appeared": c.appeared,
    })
}

/// For each metric, the comparison of its values on the baseline twins with its values on the
/// intervened ones (one value for each run: a number, `None` where the SQL gave no value, such as an
/// average of no rows, or NaN where it could not be run), as JSON: an object, or `null` where no run
/// was measured on both sides.
#[pyfunction]
pub(crate) fn simulate_compare(
    baseline: Vec<Vec<Option<f64>>>,
    simulated: Vec<Vec<Option<f64>>>,
) -> PyResult<String> {
    if baseline.len() != simulated.len() {
        return Err(PyValueError::new_err(
            "the baseline and the simulation differ in the metrics they hold",
        ));
    }
    let out: Vec<Value> = baseline
        .iter()
        .zip(&simulated)
        .map(|(b, s)| compare_runs(b, s).map_or(Value::Null, |c| comparison_json(&c)))
        .collect();
    Ok(Value::Array(out).to_string())
}

//! `konstruct._core.why_moved`.

use std::time::Duration;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use super::arith::{Formula, Tok};
use super::assemble::{DimensionPath, SourceFact};
use super::search::Options;
use super::{Cells, Pipeline, RawDimension, Report, analyse};

type Column = Vec<Option<f64>>;

const MAX_SEGMENTS: i64 = 50;
const MAX_DEPTH: i64 = 6;
const MAX_BUDGET_MS: i64 = 600_000;

fn numbers(column: Column) -> Vec<f64> {
    column.into_iter().map(|v| v.unwrap_or(0.0)).collect()
}

fn token(kind: &str, value: f64) -> PyResult<Tok> {
    Ok(match kind {
        "var" => Tok::Var(value as usize),
        "const" => Tok::Const(value),
        "+" => Tok::Add,
        "-" => Tok::Sub,
        "*" => Tok::Mul,
        "/" => Tok::Div,
        other => {
            return Err(PyValueError::new_err(format!(
                "unknown formula token {other:?}"
            )));
        }
    })
}

fn pairs<'py>(py: Python<'py>, fixed: &[(String, Option<String>)]) -> PyResult<Bound<'py, PyList>> {
    PyList::new(py, fixed.iter().map(|(d, v)| (d.clone(), v.clone())))
}

fn report_dict<'py>(py: Python<'py>, report: &Report) -> PyResult<Bound<'py, PyDict>> {
    let d = &report.decomposition;
    let out = PyDict::new(py);
    out.set_item("method", d.method.as_str())?;
    out.set_item("note", d.note.clone())?;
    out.set_item("value_a", d.value_a)?;
    out.set_item("value_b", d.value_b)?;
    out.set_item("change", d.change)?;
    out.set_item("total_a", d.total_a.clone())?;
    out.set_item("total_b", d.total_b.clone())?;
    out.set_item("factor_effects", d.factor_effects.clone())?;
    out.set_item("rate_effect", d.rate_effect)?;
    out.set_item("mix_effect", d.mix_effect)?;
    out.set_item("closure_error", d.closure_error)?;
    out.set_item("ratio", d.ratio)?;
    out.set_item("explained", report.explained)?;
    out.set_item("residual", report.residual)?;
    out.set_item("gross", report.gross)?;
    out.set_item("explained_share", report.explained_share)?;
    out.set_item("residual_up", report.residual_up)?;
    out.set_item("residual_down", report.residual_down)?;
    out.set_item("scored", report.scored)?;
    out.set_item("cut_short", report.cut_short)?;
    let segments = PyList::empty(py);
    for s in &report.segments {
        let item = PyDict::new(py);
        item.set_item("fixed", pairs(py, &s.fixed)?)?;
        item.set_item("contribution", s.contribution)?;
        item.set_item("purity", s.purity)?;
        item.set_item("cells", s.cells)?;
        item.set_item("rows_a", s.rows_a)?;
        item.set_item("rows_b", s.rows_b)?;
        item.set_item("factor_a", s.factor_a.clone())?;
        item.set_item("factor_b", s.factor_b.clone())?;
        item.set_item("last_a", s.last_a.clone())?;
        item.set_item("last_b", s.last_b.clone())?;
        item.set_item("paths", s.attribution.paths.clone())?;
        item.set_item("filters", s.attribution.filters.clone())?;
        item.set_item("facts", s.attribution.facts.clone())?;
        segments.append(item)?;
    }
    out.set_item("segments", segments)?;
    Ok(out)
}

/// The decomposition of a metric's movement over cells, the segments that explain it, and the
/// path through the pipeline that carries each. The cells arrive as columns (one list per
/// dimension and per factor and period), never row by row.
///
/// `formula` is reverse Polish: `("var", i)`, `("const", x)` and `("+" | "-" | "*" | "/", 0)`.
/// `dimensions` are `(name, values)`; `a` and `b` hold one column of sums per factor; `counts` is
/// `[rows_a, rows_b, nulls_a, nulls_b, days_a]` and `last` is `[last_a, last_b, first_a]`. `paths` are
/// `(name, source, column, loader, steps, filters)` per dimension and `facts` are
/// `(source, text)`. `options` is `(max_segments, max_depth, target, budget_ms, threads,
/// row_facts)`; `row_facts` is false when the rows' own history says nothing.
#[pyfunction]
#[pyo3(signature = (metric, formula, dimensions, a, b, counts, last, paths, facts, options))]
#[allow(clippy::too_many_arguments, clippy::type_complexity)]
pub(crate) fn why_moved<'py>(
    py: Python<'py>,
    metric: String,
    formula: Vec<(String, f64)>,
    dimensions: Vec<(String, Vec<Option<String>>)>,
    a: Vec<Column>,
    b: Vec<Column>,
    counts: Vec<Column>,
    last: Vec<Vec<Option<String>>>,
    paths: Vec<(
        String,
        String,
        String,
        Option<String>,
        Vec<String>,
        Vec<String>,
    )>,
    facts: Vec<(String, String)>,
    options: (i64, i64, f64, i64, i64, bool),
) -> PyResult<Bound<'py, PyDict>> {
    if counts.len() != 5 || last.len() != 3 {
        return Err(PyValueError::new_err(
            "counts need five columns and last three",
        ));
    }
    let toks = formula
        .iter()
        .map(|(k, v)| token(k, *v))
        .collect::<PyResult<Vec<_>>>()?;
    let formula = Formula::new(toks).map_err(|e| PyValueError::new_err(e.0))?;
    let mut counts = counts.into_iter().map(numbers);
    let (rows_a, rows_b, nulls_a, nulls_b) = (
        counts.next().unwrap_or_default(),
        counts.next().unwrap_or_default(),
        counts.next().unwrap_or_default(),
        counts.next().unwrap_or_default(),
    );
    let days_a = counts.next().unwrap_or_default();
    let mut last = last.into_iter();
    let cells = Cells {
        dimensions: dimensions
            .into_iter()
            .map(|(name, values)| RawDimension { name, values })
            .collect(),
        a: a.into_iter().map(numbers).collect(),
        b: b.into_iter().map(numbers).collect(),
        rows_a,
        rows_b,
        nulls_a,
        nulls_b,
        last_a: last.next().unwrap_or_default(),
        last_b: last.next().unwrap_or_default(),
        first_a: last.next().unwrap_or_default(),
        days_a,
    };
    let paths: Vec<DimensionPath> = paths
        .into_iter()
        .map(
            |(name, source, column, loader, steps, filters)| DimensionPath {
                name,
                source,
                column,
                loader,
                steps,
                filters,
            },
        )
        .collect();
    let facts: Vec<SourceFact> = facts
        .into_iter()
        .map(|(source, text)| SourceFact { source, text })
        .collect();
    let (segments, depth, target, budget, threads, row_facts) = options;
    if !(1..=MAX_SEGMENTS).contains(&segments) {
        return Err(PyValueError::new_err(format!(
            "segments is between 1 and {MAX_SEGMENTS}, not {segments}"
        )));
    }
    if !(1..=MAX_DEPTH).contains(&depth) {
        return Err(PyValueError::new_err(format!(
            "depth is between 1 and {MAX_DEPTH}, not {depth}"
        )));
    }
    if !(0..=MAX_BUDGET_MS).contains(&budget) {
        return Err(PyValueError::new_err(format!(
            "the time budget is between 0 and {MAX_BUDGET_MS} milliseconds, not {budget}"
        )));
    }
    if !(target > 0.0 && target <= 1.0) {
        return Err(PyValueError::new_err(
            "the target share is above 0 and at most 1",
        ));
    }
    let options = Options {
        max_segments: segments as usize,
        max_depth: depth as usize,
        target,
        budget: Duration::from_millis(budget as u64),
        threads: threads.clamp(1, 8) as usize,
    };
    let pipeline = Pipeline {
        metric: &metric,
        paths: &paths,
        facts: &facts,
        row_facts,
    };
    let report = py
        .detach(|| analyse(&formula, &cells, &pipeline, &options))
        .map_err(|e| PyValueError::new_err(e.0))?;
    report_dict(py, &report)
}

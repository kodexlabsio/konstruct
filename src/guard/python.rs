//! `konstruct._core.guard_check`, `guard_trace` and `guard_scan`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use super::{Checked, Claim, Status, Token};

fn token_dict<'py>(py: Python<'py>, token: &Token) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("text", &token.text)?;
    out.set_item("start", token.start)?;
    out.set_item("end", token.end)?;
    match token.excluded {
        Some(why) => out.set_item("excluded", why.as_str())?,
        None => {
            out.set_item("value", token.value.is_finite().then_some(token.value))?;
            out.set_item("kind", token.kind.as_str())?;
            out.set_item("currency", token.currency.clone())?;
            out.set_item("precision", token.half_step * 2.0)?;
        }
    }
    Ok(out)
}

fn checked_dict<'py>(py: Python<'py>, checked: &Checked) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("rendered", &checked.rendered)?;
    let references = PyList::empty(py);
    for r in &checked.references {
        let item = PyDict::new(py);
        item.set_item("start", r.start)?;
        item.set_item("end", r.end)?;
        item.set_item("text", &r.text)?;
        item.set_item("source", &r.source)?;
        item.set_item("expression", &r.expression)?;
        item.set_item("keys", r.keys.clone())?;
        item.set_item("value", r.value)?;
        references.append(item)?;
    }
    out.set_item("references", references)?;
    let refused = PyList::empty(py);
    for r in &checked.refused {
        let item = PyDict::new(py);
        item.set_item("start", r.start)?;
        item.set_item("end", r.end)?;
        item.set_item("text", &r.text)?;
        item.set_item("reason", &r.reason)?;
        item.set_item("hint", r.hint.clone())?;
        refused.append(item)?;
    }
    out.set_item("refused", refused)?;
    let excluded = PyList::empty(py);
    for t in &checked.excluded {
        excluded.append(token_dict(py, t)?)?;
    }
    out.set_item("excluded", excluded)?;
    let quoted = PyList::empty(py);
    for t in &checked.quoted {
        quoted.append(token_dict(py, t)?)?;
    }
    out.set_item("quoted", quoted)?;
    Ok(out)
}

fn claim_dict<'py>(py: Python<'py>, claim: &Claim) -> PyResult<Bound<'py, PyDict>> {
    let out = token_dict(py, &claim.token)?;
    out.set_item("magnitude", claim.magnitude)?;
    match &claim.status {
        Status::Backed { key, value } => {
            out.set_item("status", "backed")?;
            out.set_item("keys", vec![key.clone()])?;
            out.set_item("expression", key)?;
            out.set_item("computed", *value)?;
        }
        Status::Derived {
            expression,
            keys,
            value,
        } => {
            out.set_item("status", "derived")?;
            out.set_item("keys", keys.clone())?;
            out.set_item("expression", expression)?;
            out.set_item("computed", *value)?;
        }
        Status::Constant { key, value } => {
            out.set_item("status", "constant")?;
            out.set_item("keys", vec![key.clone()])?;
            out.set_item("expression", key)?;
            out.set_item("computed", *value)?;
        }
        Status::Quoted => out.set_item("status", "quoted")?,
        Status::Unbacked => out.set_item("status", "unbacked")?,
    }
    Ok(out)
}

/// Reads an answer written with references to computed values: the rendered answer, each
/// reference with its value, and each number written by hand that is refused. `constants` are the
/// keys of values that are constants of their query.
#[pyfunction]
#[pyo3(signature = (template, question, values, constants = Vec::new()))]
pub fn guard_check<'py>(
    py: Python<'py>,
    template: &str,
    question: &str,
    values: Vec<(String, f64)>,
    constants: Vec<String>,
) -> PyResult<Bound<'py, PyDict>> {
    let checked = py
        .detach(|| super::check_with(template, question, &values, &constants))
        .map_err(PyValueError::new_err)?;
    checked_dict(py, &checked)
}

/// What backs each number of a text written with ordinary numbers: a computed value, a
/// difference, sum, ratio or relative change of two values of one column, a constant of a query,
/// the question, or nothing.
#[pyfunction]
#[pyo3(signature = (text, question, values, constants = Vec::new()))]
pub fn guard_trace<'py>(
    py: Python<'py>,
    text: &str,
    question: &str,
    values: Vec<(String, f64)>,
    constants: Vec<String>,
) -> PyResult<Bound<'py, PyList>> {
    let claims = py
        .detach(|| super::trace_with(text, question, &values, &constants))
        .map_err(PyValueError::new_err)?;
    let out = PyList::empty(py);
    for claim in &claims {
        out.append(claim_dict(py, claim)?)?;
    }
    Ok(out)
}

/// Every token of a text that looks like a number, with what it states or why it states no
/// quantity.
#[pyfunction]
pub fn guard_scan<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyList>> {
    if text.chars().count() > super::MAX_TEXT {
        return Err(PyValueError::new_err(format!(
            "the text is longer than {} characters",
            super::MAX_TEXT
        )));
    }
    let tokens = py.detach(|| super::scan::scan(text));
    let out = PyList::empty(py);
    for token in &tokens {
        out.append(token_dict(py, token)?)?;
    }
    Ok(out)
}

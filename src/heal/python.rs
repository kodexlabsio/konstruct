//! `konstruct._core.heal_parse`, `heal_rewrite` and `heal_transform`. Each takes and gives JSON
//! text, so the module's records stay Rust's.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde_json::{Value, json};

use super::grammar::{Expr, Literal, parse};
use super::rewrite::{Cast, Change, How, Table, rewrite};
use super::shape::{self, Shaped};

fn json(text: &str, what: &str) -> PyResult<Value> {
    serde_json::from_str(text)
        .map_err(|e| PyValueError::new_err(format!("{what} is not JSON: {e}")))
}

fn strings(value: Option<&Value>) -> Vec<String> {
    value
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn text(value: &Value, key: &str) -> Result<String, String> {
    value
        .get(key)
        .and_then(Value::as_str)
        .map(str::to_string)
        .ok_or_else(|| format!("a change has no {key}"))
}

fn change(value: &Value) -> Result<Shaped, String> {
    let kind = text(value, "kind")?;
    let how = match kind.as_str() {
        "rename" => How::Rename {
            to: text(value, "to")?,
            quoted: value
                .get("to_quoted")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            written: value
                .get("to_written")
                .and_then(Value::as_str)
                .map(str::to_string),
        },
        "replace" => How::Replace {
            expr: value
                .get("tree")
                .and_then(Expr::from_json)
                .ok_or("a replacement has no expression")?,
            cast: value
                .get("division_cast")
                .and_then(Value::as_object)
                .map(|c| Cast {
                    wide: c.get("wide").and_then(Value::as_str).map(str::to_string),
                    back: c.get("back").and_then(Value::as_str).map(str::to_string),
                }),
        },
        "move" => How::Move {
            target: strings(value.get("target_key")),
            target_column: text(value, "target_column")?,
            via: text(value, "via")?,
            target_via: text(value, "target_via")?,
        },
        "recode" => How::Recode {
            from: value
                .get("from")
                .and_then(Literal::from_json)
                .ok_or("a recode has no old value")?,
            to: value
                .get("to")
                .and_then(Literal::from_json)
                .ok_or("a recode has no new value")?,
        },
        other => return Err(format!("no change of kind {other}")),
    };
    Ok(Shaped {
        change: Change {
            table: strings(value.get("key")),
            column: text(value, "column")?,
            how,
        },
        table: value
            .get("twin_table")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        target: value
            .get("twin_target")
            .and_then(Value::as_str)
            .map(str::to_string),
    })
}

fn changes(value: &Value) -> PyResult<Vec<Shaped>> {
    value
        .as_array()
        .ok_or_else(|| PyValueError::new_err("the changes are a list"))?
        .iter()
        .map(|c| change(c).map_err(PyValueError::new_err))
        .collect()
}

/// The statements of a change, as a JSON list; raises `ValueError` for text that is not the
/// grammar, saying what and where.
#[pyfunction]
pub(crate) fn heal_parse(text: &str) -> PyResult<String> {
    let statements = parse(text).map_err(PyValueError::new_err)?;
    Ok(Value::Array(statements.iter().map(|s| s.to_json()).collect()).to_string())
}

/// The edits that make the SQL `sql` read the changed tables in their new shape. `changes` are
/// the resolved statements (each with its table's `key` as parts) and `catalog` the tables whose
/// columns are known, `{parts, columns}`. JSON: the statements found and the edits.
#[pyfunction]
pub(crate) fn heal_rewrite(
    py: Python<'_>,
    sql: &str,
    changes_json: &str,
    catalog: &str,
) -> PyResult<String> {
    let shaped = changes(&json(changes_json, "the changes")?)?;
    let catalog: Vec<Table> = json(catalog, "the catalog")?
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default()
        .iter()
        .map(|t| Table {
            parts: strings(t.get("parts")),
            columns: strings(t.get("columns")),
            exact: t.get("exact").and_then(Value::as_bool).unwrap_or(false),
            written: strings(t.get("written")),
            calls: strings(t.get("calls")),
        })
        .collect();
    let list: Vec<Change> = shaped.into_iter().map(|s| s.change).collect();
    let out = py.detach(|| rewrite(sql, &list, &catalog));
    Ok(out.to_json(sql).to_string())
}

/// The SQL that gives a twin the new shape, and the checks it must pass. `tables` are the twin's
/// tables, `{name, columns: [[name, type], ...]}`. Raises `ValueError` for a twin that cannot hold
/// the change.
#[pyfunction]
pub(crate) fn heal_transform(changes_json: &str, tables: &str) -> PyResult<String> {
    let shaped = changes(&json(changes_json, "the changes")?)?;
    let tables: Vec<shape::Table> = json(tables, "the tables")?
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or_default()
        .iter()
        .map(|t| shape::Table {
            name: t
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            columns: t
                .get("columns")
                .and_then(Value::as_array)
                .map(|a| {
                    a.iter()
                        .filter_map(|c| {
                            let c = c.as_array()?;
                            Some((
                                c.first()?.as_str()?.to_string(),
                                c.get(1)?.as_str()?.to_string(),
                            ))
                        })
                        .collect()
                })
                .unwrap_or_default(),
        })
        .collect();
    let out = shape::transform(&shaped, &tables).map_err(PyValueError::new_err)?;
    Ok(json!({
        "before": out.before,
        "after": out.after,
        "checks": out.checks.iter().map(|c| json!({"sql": c.sql, "message": c.message, "statement": c.statement})).collect::<Vec<_>>(),
        "coverage": out.coverage.iter().map(|c| json!({"sql": c.sql, "message": c.message, "statement": c.statement})).collect::<Vec<_>>(),
        "assumptions": out.assumptions.iter().map(|a| json!({"statement": a.statement, "text": a.text})).collect::<Vec<_>>(),
    })
    .to_string())
}

//! `konstruct._core`'s `usage_*` functions: the SQL of each query-history reader, the counts per
//! column, and the query texts of a history.

use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString};

use super::{Tally, Text, Window};
use crate::python::{key, string};

/// An `int`'s digits as `str` writes them, whatever its size.
fn digits(number: &Bound<'_, PyInt>) -> PyResult<String> {
    Ok(number.str()?.to_string())
}

/// The window of a query: `days` and, where the query has a limit, `max_queries`.
fn window<'a>(days: &'a str, max_queries: &'a str, exclude_users: &'a [String]) -> Window<'a> {
    Window {
        days,
        max_queries,
        exclude_users,
    }
}

/// The SQL that counts the columns read, from Snowflake's access history.
#[pyfunction]
pub(crate) fn usage_snowflake_sql(
    days: &Bound<'_, PyInt>,
    exclude_users: Vec<String>,
    base: bool,
) -> PyResult<String> {
    Ok(super::snowflake_sql(
        window(&digits(days)?, "", &exclude_users),
        base,
    ))
}

/// The SQL that counts the columns read, from Databricks' column lineage.
#[pyfunction]
pub(crate) fn usage_databricks_sql(
    days: &Bound<'_, PyInt>,
    exclude_users: Vec<String>,
) -> PyResult<String> {
    Ok(super::databricks_sql(window(
        &digits(days)?,
        "",
        &exclude_users,
    )))
}

/// The SQL that lists the distinct queries of a BigQuery project's jobs.
#[pyfunction]
pub(crate) fn usage_bigquery_sql(
    project: &str,
    region: &str,
    days: &Bound<'_, PyInt>,
    exclude_users: Vec<String>,
    max_queries: &Bound<'_, PyInt>,
) -> PyResult<String> {
    let (days, limit) = (digits(days)?, digits(max_queries)?);
    Ok(super::bigquery_sql(
        project,
        region,
        window(&days, &limit, &exclude_users),
    ))
}

/// The SQL that lists the distinct query texts of Snowflake's query history.
#[pyfunction]
pub(crate) fn usage_snowflake_history_sql(
    days: &Bound<'_, PyInt>,
    exclude_users: Vec<String>,
    max_queries: &Bound<'_, PyInt>,
) -> PyResult<String> {
    let (days, limit) = (digits(days)?, digits(max_queries)?);
    Ok(super::snowflake_history_sql(window(
        &days,
        &limit,
        &exclude_users,
    )))
}

/// The SQL that lists the distinct statement texts of Databricks' query history.
#[pyfunction]
pub(crate) fn usage_databricks_history_sql(
    days: &Bound<'_, PyInt>,
    exclude_users: Vec<String>,
    max_queries: &Bound<'_, PyInt>,
) -> PyResult<String> {
    let (days, limit) = (digits(days)?, digits(max_queries)?);
    Ok(super::databricks_history_sql(window(
        &days,
        &limit,
        &exclude_users,
    )))
}

/// A column with its queries and users: relation, column, runs and distinct users.
type Column = (Py<PyString>, Py<PyString>, i64, usize);

/// Runs and distinct users per column of the `(text, user, runs)` rows, as `(relation, column,
/// queries, users)` in order. The rows are taken one at a time, and only the distinct texts and
/// users are kept. `parse` gives the `(relation, column)` pairs a text reads; it is called once
/// per distinct text, and a text it raises an `Exception` for is skipped.
#[pyfunction]
pub(crate) fn usage_aggregate(
    rows: &Bound<'_, PyAny>,
    parse: &Bound<'_, PyAny>,
) -> PyResult<Vec<Column>> {
    let py = rows.py();
    let mut tally = Tally::default();
    for row in rows.try_iter()? {
        let (query, user, count): (Bound<'_, PyAny>, Bound<'_, PyAny>, i64) = row?.extract()?;
        if !query.is_truthy()? {
            continue;
        }
        let query = query.cast_into::<PyString>()?;
        let user = if user.is_truthy()? {
            Some(user.cast_into::<PyString>()?)
        } else {
            None
        };
        let user = user.as_ref().map(key).transpose()?;
        tally.add(&key(&query)?, user.as_deref(), count, || {
            match parse.call1((&query,)) {
                Ok(found) => {
                    let pairs: Vec<(Bound<'_, PyString>, Bound<'_, PyString>)> = found.extract()?;
                    pairs
                        .iter()
                        .map(|(r, c)| Ok((key(r)?.into_owned(), key(c)?.into_owned())))
                        .collect()
                }
                Err(error) if error.is_instance_of::<PyException>(py) => Ok(Vec::new()),
                Err(error) => Err(error),
            }
        })?;
    }
    tally
        .finish()
        .into_iter()
        .map(|found| {
            Ok((
                string(py, &found.relation)?.unbind(),
                string(py, &found.column)?.unbind(),
                found.queries,
                found.users,
            ))
        })
        .collect()
}

/// A query of a history that a warehouse showed: text, user and runs.
type Shown<'py> = (Bound<'py, PyString>, Option<Bound<'py, PyString>>, i64);

/// `runs` as Python's `int()` reads it, so a numeral, a float or an `int` subclass is accepted
/// as it was before; an exact `int` is taken as it is.
fn runs_of(runs: &Bound<'_, PyAny>) -> PyResult<i64> {
    if runs.is_exact_instance_of::<PyInt>() {
        return runs.extract();
    }
    runs.py().get_type::<PyInt>().call1((runs,))?.extract()
}

/// The `(text, user, runs)` rows of a history, split into the queries shown as `(text, user,
/// runs)`, the runs withheld (texts equal to `redacted` once stripped) and the notes on them.
/// The runs of a row with no text are never read.
#[pyfunction]
#[pyo3(signature = (rows, redacted=None))]
pub(crate) fn usage_history<'py>(
    rows: &Bound<'py, PyAny>,
    redacted: Option<&str>,
) -> PyResult<(Vec<Shown<'py>>, i64, Vec<String>)> {
    let mut shown = Vec::new();
    let mut withheld = 0_i64;
    for row in rows.try_iter()? {
        let (text, user, runs): (Bound<'_, PyAny>, Bound<'_, PyAny>, Bound<'_, PyAny>) =
            row?.extract()?;
        if !text.is_truthy()? {
            continue;
        }
        let text = text.str()?;
        match super::classify(&key(&text)?, redacted) {
            Text::Blank => {}
            Text::Withheld => withheld = withheld.saturating_add(runs_of(&runs)?),
            Text::Shown => {
                let user = if user.is_truthy()? {
                    Some(user.str()?)
                } else {
                    None
                };
                shown.push((text, user, runs_of(&runs)?));
            }
        }
    }
    Ok((
        shown,
        withheld,
        super::withheld_note(withheld).into_iter().collect(),
    ))
}

/// Adds the placeholder Databricks gives for a statement it withholds.
pub(crate) fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("USAGE_DATABRICKS_REDACTED", super::DATABRICKS_REDACTED)
}

//! `konstruct._core` names for the join search: `SketchBuilder`, `ColumnSketch`, `sketch_csv`
//! and `find_joins`.

use std::path::PathBuf;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyFloat, PyInt, PyString};

use super::csv::{self, Limits};
use super::find::{self, Column, Options};
use super::{Builder, Sketch};

/// What a column holds, as the search sees it.
#[pyclass(frozen, name = "ColumnSketch", from_py_object)]
#[derive(Clone)]
pub struct ColumnSketch(Sketch);

#[pymethods]
impl ColumnSketch {
    /// The non-null values read, repeats included.
    #[getter]
    fn rows(&self) -> u64 {
        self.0.rows()
    }

    #[getter]
    fn nulls(&self) -> u64 {
        self.0.nulls()
    }

    /// The distinct values: exact when `exact`, else an estimate with `distinct_error` as its
    /// relative standard error.
    #[getter]
    fn distinct(&self) -> f64 {
        self.0.distinct()
    }

    #[getter]
    fn distinct_error(&self) -> f64 {
        self.0.distinct_error()
    }

    #[getter]
    fn exact(&self) -> bool {
        self.0.is_exact()
    }

    /// Whether the source stopped at its row limit.
    #[getter]
    fn truncated(&self) -> bool {
        self.0.is_truncated()
    }

    /// Whether no value repeats among the rows read, which only a column held whole shows.
    #[getter]
    fn strictly_unique(&self) -> bool {
        self.0.is_strictly_unique()
    }

    /// Whether the values are of a kind a join is made on (not floats, booleans, dates or times).
    #[getter]
    fn joinable(&self) -> bool {
        self.0.is_joinable()
    }

    #[getter]
    fn integer(&self) -> bool {
        self.0.is_integer()
    }

    /// Whether the column is a key: its rows are distinct values.
    #[getter]
    fn unique(&self) -> bool {
        self.0.is_unique(0.98)
    }

    #[getter]
    fn uniqueness(&self) -> f64 {
        self.0.uniqueness()
    }
}

/// Reads a column's values into a sketch: `add_rows` takes the rows a database cursor returns.
#[pyclass(name = "SketchBuilder")]
pub struct SketchBuilder(Option<Builder>);

#[pymethods]
impl SketchBuilder {
    #[new]
    #[pyo3(signature = (k=super::DEFAULT_K))]
    fn new(k: usize) -> Self {
        Self(Some(Builder::new(k)))
    }

    /// Adds the value at `column` of every row (a tuple), or the row itself when it is not one.
    #[pyo3(signature = (rows, column=0))]
    fn add_rows(&mut self, rows: &Bound<'_, PyAny>, column: usize) -> PyResult<()> {
        let builder = self
            .0
            .as_mut()
            .ok_or_else(|| PyValueError::new_err("the sketch is finished"))?;
        for row in rows.try_iter()? {
            let row = row?;
            let value = match row.cast::<pyo3::types::PyTuple>() {
                Ok(tuple) => tuple.get_item(column)?,
                Err(_) => row,
            };
            add_value(builder, &value)?;
        }
        Ok(())
    }

    /// The sketch; `truncated` says the rows stopped at a limit.
    #[pyo3(signature = (truncated=false))]
    fn finish(&mut self, truncated: bool) -> PyResult<ColumnSketch> {
        let builder = self
            .0
            .take()
            .ok_or_else(|| PyValueError::new_err("the sketch is finished"))?;
        Ok(ColumnSketch(builder.finish(truncated)))
    }
}

fn add_value(builder: &mut Builder, value: &Bound<'_, PyAny>) -> PyResult<()> {
    if value.is_none() {
        builder.add_null();
    } else if value.is_instance_of::<PyBool>() {
        builder.add_flagged(if value.is_truthy()? { "true" } else { "false" });
    } else if value.is_instance_of::<PyInt>() {
        match value.extract::<i64>() {
            Ok(integer) => builder.add_integer(integer),
            Err(_) => builder.add(&value.str()?.to_cow()?),
        }
    } else if let Ok(text) = value.cast::<PyString>() {
        builder.add(&text.to_cow()?);
    } else if value.is_instance_of::<PyFloat>() {
        let float = value.extract::<f64>()?;
        if float.fract() == 0.0 && float.abs() < 1e15 {
            builder.add_integer(float as i64);
        } else {
            builder.add_flagged(&value.str()?.to_cow()?);
        }
    } else if value.hasattr("isoformat")? {
        // A date, a time or a timestamp.
        builder.add_flagged(&value.str()?.to_cow()?);
    } else {
        // Decimal, UUID, bytes and the rest: as text.
        builder.add(&value.str()?.to_cow()?);
    }
    Ok(())
}

/// The columns of the CSV file at `relative` under `root`, each a name and its sketch; None when
/// it is no regular file under real directories, or no CSV. Reading stops at `rows` data rows or
/// `bytes` bytes.
#[pyfunction]
#[pyo3(signature = (root, relative, *, k=super::DEFAULT_K, rows=1_000_000, bytes=536_870_912, delimiter=None, header=true))]
#[allow(clippy::too_many_arguments)]
pub fn sketch_csv(
    py: Python<'_>,
    root: PathBuf,
    relative: &str,
    k: usize,
    rows: u64,
    bytes: u64,
    delimiter: Option<&str>,
    header: bool,
) -> Option<Vec<(String, ColumnSketch)>> {
    let delimiter = delimiter.and_then(|d| match d.as_bytes() {
        b"\\t" => Some(b'\t'),
        other => other.first().copied(),
    });
    let limits = Limits { rows, bytes };
    py.detach(|| csv::sketch_file(&root, relative, k, limits, delimiter, header))
        .map(|found| {
            found
                .into_iter()
                .map(|(name, sketch)| (name, ColumnSketch(sketch)))
                .collect()
        })
}

/// A join the data supports.
#[pyclass(frozen, get_all, name = "FoundJoin")]
pub struct FoundJoin {
    pub referring: usize,
    pub key: usize,
    pub containment: f64,
    pub low: f64,
    pub high: f64,
    pub sample: u64,
    pub exact: bool,
    pub coverage: f64,
    pub cardinality: &'static str,
    pub affinity: f64,
    pub score: f64,
    pub confidence: &'static str,
    pub alternatives: usize,
    pub key_truncated: bool,
}

/// What each stage of the search kept.
#[pyclass(frozen, get_all, name = "JoinStats")]
pub struct JoinStats {
    pub columns: usize,
    pub referring: usize,
    pub keys: usize,
    pub pairs: u64,
    pub after_cardinality: u64,
    pub after_probe: u64,
    pub compared: u64,
}

/// The joins the data supports among `columns` (each a relation key, a name and a sketch), best
/// first, and what each stage of the search kept.
#[pyfunction]
#[pyo3(signature = (columns, *, min_containment=0.95, key_uniqueness=0.98, min_distinct=2.0, use_names=true))]
pub fn find_joins(
    py: Python<'_>,
    columns: Vec<(String, String, ColumnSketch)>,
    min_containment: f64,
    key_uniqueness: f64,
    min_distinct: f64,
    use_names: bool,
) -> (Vec<FoundJoin>, JoinStats) {
    let columns: Vec<Column> = columns
        .into_iter()
        .map(|(table, name, sketch)| Column {
            table,
            name,
            sketch: sketch.0,
        })
        .collect();
    let options = Options {
        min_containment,
        key_uniqueness,
        min_distinct,
        use_names,
    };
    let (joins, stats) = py.detach(|| find::find(&columns, &options));
    let joins = joins
        .into_iter()
        .map(|j| FoundJoin {
            referring: j.referring,
            key: j.key,
            containment: j.containment.estimate,
            low: j.containment.low,
            high: j.containment.high,
            sample: j.containment.sample,
            exact: j.containment.exact,
            coverage: j.coverage,
            cardinality: j.cardinality,
            affinity: j.affinity,
            score: j.score,
            confidence: j.confidence,
            alternatives: j.alternatives,
            key_truncated: j.key_truncated,
        })
        .collect();
    let stats = JoinStats {
        columns: stats.columns,
        referring: stats.referring,
        keys: stats.keys,
        pairs: stats.pairs,
        after_cardinality: stats.after_cardinality,
        after_probe: stats.after_probe,
        compared: stats.compared,
    };
    (joins, stats)
}

/// The share of `inner`'s distinct values found in `outer`, as `(estimate, low, high, sample,
/// exact)`; None when none of them can be judged.
#[pyfunction]
pub fn sketch_containment(
    inner: &ColumnSketch,
    outer: &ColumnSketch,
) -> Option<(f64, f64, f64, u64, bool)> {
    super::containment(&inner.0, &outer.0).map(|c| (c.estimate, c.low, c.high, c.sample, c.exact))
}

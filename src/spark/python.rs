//! `konstruct.inputs.spark`: the SQL a Spark job runs, read from its file.

use pyo3::prelude::*;

/// One expectation: its line, table, name, constraint and action.
type Expectation = (usize, String, String, String, String);

/// One change feed: its line, target, source, keys, sequence and the kind of history it keeps.
type Feed = (usize, String, String, Vec<String>, Option<String>, u8);

/// One statement: its line, its SQL, and whether only its tables are known.
type Statement = (usize, String, bool);

type Read = (Vec<Statement>, Vec<String>, Vec<Expectation>, Vec<Feed>);

/// The statements (line and SQL), problems, expectations and change feeds of the file at `path` whose text is
/// `text`. Nothing in it is imported or run.
#[pyfunction]
pub fn spark_read(py: Python<'_>, path: &str, text: &str) -> Read {
    let job = py.detach(|| super::read(path, text));
    (
        job.statements
            .into_iter()
            .map(|s| (s.line, s.sql, s.table_only))
            .collect(),
        job.problems,
        job.expectations
            .into_iter()
            .map(|e| (e.line, e.target, e.name, e.constraint, e.action))
            .collect(),
        job.feeds
            .into_iter()
            .map(|f| (f.line, f.target, f.source, f.keys, f.sequence, f.scd_type))
            .collect(),
    )
}

/// Whether the file at `path` with this text is worth reading as a Spark job.
#[pyfunction]
pub fn spark_looks_like(path: &str, text: &str) -> bool {
    super::looks_like(path, text)
}

/// One task: key, kind, path, pipeline and the keys it depends on.
type Task = (String, String, Option<String>, Option<String>, Vec<String>);

/// The jobs (name and tasks) and pipelines (name and paths) of a bundle file's bytes. Raises
/// `ValueError` for text that is not YAML.
#[pyfunction]
#[allow(clippy::type_complexity)]
pub fn bundle_read(
    py: Python<'_>,
    data: &[u8],
) -> PyResult<(Vec<(String, Vec<Task>)>, Vec<(String, Vec<String>)>)> {
    let bundle = py
        .detach(|| super::bundle::read(data))
        .map_err(pyo3::exceptions::PyValueError::new_err)?;
    Ok((
        bundle
            .jobs
            .into_iter()
            .map(|job| {
                let tasks = job
                    .tasks
                    .into_iter()
                    .map(|t| (t.key, t.kind.to_owned(), t.path, t.pipeline, t.depends_on))
                    .collect();
                (job.name, tasks)
            })
            .collect(),
        bundle
            .pipelines
            .into_iter()
            .map(|p| (p.name, p.paths))
            .collect(),
    ))
}

/// The files among `candidates` that `reference` names, as a task of the bundle file
/// `declared_in` does.
#[pyfunction]
pub fn bundle_match(reference: &str, declared_in: &str, candidates: Vec<String>) -> Vec<String> {
    super::bundle::matches(reference, declared_in, &candidates)
}

/// Whether a YAML file declares bundle resources.
#[pyfunction]
pub fn bundle_looks_like(text: &str, name: &str) -> bool {
    super::bundle::looks_like(text, name)
}

/// The files a bundle's references can name, indexed once.
#[pyclass(module = "konstruct.inputs.bundle")]
pub struct BundleFiles {
    inner: super::bundle::FileIndex,
}

#[pymethods]
impl BundleFiles {
    #[new]
    fn new(files: Vec<String>) -> Self {
        Self {
            inner: super::bundle::FileIndex::new(files),
        }
    }

    /// The files that `reference`, declared in `declared_in`, names. Raises `ValueError` where
    /// there are more distinct patterns than one index matches.
    fn matches(&mut self, reference: &str, declared_in: &str) -> PyResult<Vec<String>> {
        self.inner
            .matches(reference, declared_in)
            .map_err(pyo3::exceptions::PyValueError::new_err)
    }
}

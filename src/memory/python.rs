//! `konstruct._core.MemoryStore` and `memory_digest`.
//!
//! Every method returns an error to Python rather than panicking: a store read from disk is
//! input, and its faults are `ValueError` or `OSError`.

use std::collections::HashMap;
use std::path::PathBuf;

use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use super::store::{Change, Entry, Invalidation, Pin, Status, Store, StoreError, digest_hex};

fn error(error: StoreError) -> PyErr {
    match error {
        StoreError::Invalid(why) => PyValueError::new_err(why),
        StoreError::Io(error, path) => PyOSError::new_err(format!("{}: {error}", path.display())),
    }
}

fn change_dict<'py>(py: Python<'py>, change: &Change) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("key", &change.key)?;
    out.set_item("before", &change.before)?;
    out.set_item("after", change.after.as_deref())?;
    Ok(out)
}

fn entry_dict<'py>(py: Python<'py>, entry: &Entry) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("id", &entry.id)?;
    out.set_item("kind", &entry.kind)?;
    out.set_item("seq", entry.seq)?;
    out.set_item("summary", &entry.summary)?;
    out.set_item("status", entry.status.as_str())?;
    let pins = PyList::empty(py);
    for pin in &entry.pins {
        pins.append((&pin.key, &pin.digest))?;
    }
    out.set_item("pins", pins)?;
    let changes = PyList::empty(py);
    for change in &entry.changes {
        changes.append(change_dict(py, change)?)?;
    }
    out.set_item("changes", changes)?;
    out.set_item("reason", entry.reason.as_deref())?;
    out.set_item("replaced_by", entry.replaced_by.as_deref())?;
    Ok(out)
}

fn statuses(names: Option<Vec<String>>) -> PyResult<Vec<Status>> {
    names
        .unwrap_or_default()
        .iter()
        .map(|name| {
            Status::parse(name).ok_or_else(|| {
                PyValueError::new_err(format!(
                    "a status is fresh, stale, superseded or dropped, not {name}"
                ))
            })
        })
        .collect()
}

/// The crew's business memory in one directory: items pinned to the facts they rest on, marked
/// stale when one changes.
#[pyclass(module = "konstruct.analysis.memory")]
pub struct MemoryStore {
    store: Store,
}

impl MemoryStore {
    fn invalidation<'py>(
        &self,
        py: Python<'py>,
        found: &Invalidation,
    ) -> PyResult<Bound<'py, PyDict>> {
        let out = PyDict::new(py);
        let stale = PyList::empty(py);
        for (at, _) in &found.stale {
            if let Some(entry) = self.store.entries().get(*at) {
                stale.append(entry_dict(py, entry)?)?;
            }
        }
        out.set_item("stale", stale)?;
        out.set_item("keys_visited", found.keys_visited)?;
        out.set_item("pins_visited", found.pins_visited)?;
        Ok(out)
    }
}

#[pymethods]
impl MemoryStore {
    #[new]
    fn new(py: Python<'_>, directory: PathBuf) -> PyResult<Self> {
        let store = py.detach(|| Store::open(&directory)).map_err(error)?;
        Ok(Self { store })
    }

    /// The directory the store is in.
    #[getter]
    fn directory(&self) -> PathBuf {
        self.store.directory().to_path_buf()
    }

    /// Store an item and write its object file; returns its id and whether it is new.
    #[pyo3(signature = (kind, body, pins, summary=""))]
    fn add(
        &mut self,
        kind: &str,
        body: &str,
        pins: Vec<(String, String)>,
        summary: &str,
    ) -> PyResult<(String, bool)> {
        let pins = pins
            .into_iter()
            .map(|(key, digest)| Pin { key, digest })
            .collect();
        self.store.add(kind, body, pins, summary).map_err(error)
    }

    /// The body of an item as JSON text, checked against its id.
    fn body(&self, id: &str) -> PyResult<String> {
        self.store.body(id).map_err(error)
    }

    /// One item, or None.
    fn entry<'py>(&self, py: Python<'py>, id: &str) -> PyResult<Option<Bound<'py, PyDict>>> {
        self.store.entry(id).map(|e| entry_dict(py, e)).transpose()
    }

    /// Every item, in the order stored, or those of the statuses given.
    #[pyo3(signature = (statuses=None))]
    fn entries<'py>(
        &self,
        py: Python<'py>,
        statuses: Option<Vec<String>>,
    ) -> PyResult<Bound<'py, PyList>> {
        let wanted = self::statuses(statuses)?;
        let out = PyList::empty(py);
        for entry in self.store.entries() {
            if wanted.is_empty() || wanted.contains(&entry.status) {
                out.append(entry_dict(py, entry)?)?;
            }
        }
        Ok(out)
    }

    /// Each distinct key a fresh item is pinned to.
    fn live_keys(&self) -> Vec<String> {
        self.store.live_keys()
    }

    /// Mark stale every fresh item a pin of which no longer has its digest in `current` (a key
    /// missing, or None, is a fact that is gone). Returns the items made stale and the work done.
    fn invalidate<'py>(
        &mut self,
        py: Python<'py>,
        current: HashMap<String, Option<String>>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let found = py.detach(|| self.store.invalidate(&current));
        self.invalidation(py, &found)
    }

    /// Mark stale every fresh item pinned to a key a change names: `(key, before, after)`, with
    /// after None for a fact that is gone.
    fn apply<'py>(
        &mut self,
        py: Python<'py>,
        changes: Vec<(String, String, Option<String>)>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let changes: Vec<Change> = changes
            .into_iter()
            .map(|(key, before, after)| Change { key, before, after })
            .collect();
        let found = py.detach(|| self.store.apply(&changes));
        self.invalidation(py, &found)
    }

    /// The changes from one map of facts to another, as `(key, before, after)`.
    #[staticmethod]
    fn diff(
        before: HashMap<String, String>,
        after: HashMap<String, String>,
    ) -> Vec<(String, String, Option<String>)> {
        Store::diff(&before, &after)
            .into_iter()
            .map(|c| (c.key, c.before, c.after))
            .collect()
    }

    /// Take an item out of memory.
    fn drop(&mut self, id: &str, reason: &str) -> PyResult<()> {
        self.store.drop_item(id, reason).map_err(error)
    }

    /// Mark `old` replaced by `new`.
    fn supersede(&mut self, old: &str, new: &str) -> PyResult<()> {
        self.store.supersede(old, new).map_err(error)
    }

    /// The items whose summary holds the most of the words of `text`, best first.
    #[pyo3(signature = (text, statuses=None, limit=20))]
    fn search<'py>(
        &self,
        py: Python<'py>,
        text: &str,
        statuses: Option<Vec<String>>,
        limit: usize,
    ) -> PyResult<Bound<'py, PyList>> {
        let wanted = self::statuses(statuses)?;
        let words: Vec<String> = text
            .split(|c: char| !c.is_alphanumeric() && c != '_')
            .filter(|w| w.chars().count() >= 3)
            .take(32)
            .map(str::to_lowercase)
            .collect();
        let out = PyList::empty(py);
        for at in self.store.search(&words, &wanted, limit.min(1_000)) {
            if let Some(entry) = self.store.entries().get(at) {
                out.append(entry_dict(py, entry)?)?;
            }
        }
        Ok(out)
    }

    /// Keep a value a metric was observed at.
    fn observe(&mut self, metric: &str, value: f64) -> PyResult<()> {
        self.store.observe(metric, value).map_err(error)
    }

    /// The values a metric was observed at, the latest last.
    fn observed(&self, metric: &str) -> Vec<f64> {
        self.store.observed(metric).to_vec()
    }

    /// The range a metric's next value is expected in, or None with too few values.
    #[pyo3(signature = (metric, width=3.0))]
    fn band<'py>(
        &self,
        py: Python<'py>,
        metric: &str,
        width: f64,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(band) = self.store.band(metric, width) else {
            return Ok(None);
        };
        let out = PyDict::new(py);
        out.set_item("count", band.count)?;
        out.set_item("mean", band.mean)?;
        out.set_item("deviation", band.deviation)?;
        out.set_item("low", band.low)?;
        out.set_item("high", band.high)?;
        out.set_item("min", band.min)?;
        out.set_item("max", band.max)?;
        Ok(Some(out))
    }

    /// Write `index.json` whole.
    fn save(&mut self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.store.save()).map_err(error)
    }

    fn __len__(&self) -> usize {
        self.store.entries().len()
    }
}

/// The hex SHA-256 of `data`, text or bytes: the digest a pin holds for a definition or a file.
#[pyfunction]
pub fn memory_digest(data: &Bound<'_, PyAny>) -> PyResult<String> {
    if let Ok(text) = data.extract::<&str>() {
        return Ok(digest_hex(text.as_bytes()));
    }
    let bytes: &[u8] = data.extract()?;
    Ok(digest_hex(bytes))
}

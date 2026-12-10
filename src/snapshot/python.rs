//! `konstruct._core`'s `SnapshotListing` and `snapshot_*` functions, behind
//! `konstruct.engine.snapshot`.

use std::collections::{HashMap, HashSet};

use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyModule, PySet, PyString, PyTuple};

use super::{LFS_POINTER, Listing, NotANumber, attributes, bytes_repr};

/// A commit's listing, and what is decided from it as the tree is written: see
/// `konstruct.engine.snapshot.write_tree`, which calls each method in turn.
#[pyclass(module = "konstruct.engine.snapshot")]
pub struct SnapshotListing {
    inner: Listing,
}

fn blobs<'py>(py: Python<'py>, list: &[Vec<u8>]) -> PyResult<Bound<'py, PyList>> {
    PyList::new(py, list.iter().map(|blob| PyBytes::new(py, blob)))
}

fn missing(py: Python<'_>, blob: &[u8]) -> PyErr {
    PyKeyError::new_err((PyBytes::new(py, blob).unbind(),))
}

/// Whether `only` (a callable, or none) chooses `name`.
fn choose(only: Option<&Bound<'_, PyAny>>, name: &str) -> PyResult<bool> {
    match only {
        None => Ok(true),
        Some(only) => only.call1((name,))?.is_truthy(),
    }
}

#[pymethods]
impl SnapshotListing {
    /// Read `git ls-tree -r -z -l` output, keeping the files and links under `scope`.
    #[new]
    fn new(stdout: &[u8], scope: &str) -> PyResult<Self> {
        let inner = Listing::read(stdout, scope).map_err(|NotANumber(text)| {
            PyValueError::new_err(format!(
                "invalid literal for int() with base 10: {}",
                bytes_repr(&text)
            ))
        })?;
        Ok(Self { inner })
    }

    /// Keep the files `only` chooses (every one when it is none); returns the kept data files.
    #[pyo3(signature = (only=None))]
    fn keep<'py>(
        &mut self,
        py: Python<'py>,
        only: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyList>> {
        self.inner.keep(|name| choose(only.as_ref(), name))?;
        PyList::new(py, self.inner.data())
    }

    /// The blobs to read to tell a Git LFS pointer from data.
    fn pointers<'py>(
        &mut self,
        py: Python<'py>,
        changed: HashSet<String>,
    ) -> PyResult<Bound<'py, PyList>> {
        blobs(py, &self.inner.pointers(&changed))
    }

    /// The files the commit holds and the data files among them that are not the data, as paths
    /// from the directory.
    fn settle<'py>(
        &mut self,
        py: Python<'py>,
        changed: HashSet<String>,
        pointed: &Bound<'py, PyDict>,
    ) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyList>)> {
        let mut starts: HashMap<Vec<u8>, bool> = HashMap::new();
        for (blob, content) in pointed.iter() {
            let blob = blob.cast_into::<PyBytes>()?;
            let content = content.cast_into::<PyBytes>()?;
            starts.insert(
                blob.as_bytes().to_vec(),
                content.as_bytes().starts_with(LFS_POINTER),
            );
        }
        match self
            .inner
            .settle(&changed, |blob| starts.get(blob).copied())
        {
            Ok((held, unread)) => Ok((PyList::new(py, held)?, PyList::new(py, unread)?)),
            Err(blob) => Err(missing(py, &blob)),
        }
    }

    /// Choose the links `only` chooses; returns the blobs to read for where they lead.
    #[pyo3(signature = (only=None))]
    fn links<'py>(
        &mut self,
        py: Python<'py>,
        only: Option<Bound<'py, PyAny>>,
    ) -> PyResult<Bound<'py, PyList>> {
        let found = self.inner.links(|name| choose(only.as_ref(), name))?;
        blobs(py, &found)
    }

    /// Write each chosen link as the file it leads to, where it leads to one.
    fn follow(&mut self, py: Python<'_>, read: &Bound<'_, PyDict>) -> PyResult<()> {
        self.inner.follow(|blob| {
            let key = PyBytes::new(py, blob);
            match read.get_item(&key)? {
                Some(content) => Ok(content.cast_into::<PyBytes>()?.as_bytes().to_vec()),
                None => Err(missing(py, blob)),
            }
        })
    }

    /// What a tree written before needs done to be the commit's: the names `present` holds that
    /// the commit does not, sorted, and each blob to write with the names it is written as, for
    /// the files whose blob is not the one `present` holds.
    #[allow(clippy::type_complexity)]
    fn plan<'py>(
        &self,
        py: Python<'py>,
        present: &Bound<'py, PyDict>,
    ) -> PyResult<(Bound<'py, PyList>, Bound<'py, PyList>)> {
        // Borrowed from the dictionary's own strings and bytes: nothing of it is copied.
        let held: Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)> = present.iter().collect();
        let mut seen: HashMap<&str, &[u8]> = HashMap::with_capacity(held.len());
        for (name, blob) in &held {
            let name = name.cast::<PyString>()?.to_str()?;
            // A record that holds something else than bytes holds a blob no file is written from.
            seen.insert(
                name,
                blob.cast::<PyBytes>().map_or(&[][..], |b| b.as_bytes()),
            );
        }
        let (gone, wanted) = self.inner.plan(&seen);
        let mut out = Vec::with_capacity(wanted.len());
        for (blob, names) in wanted {
            out.push(PyTuple::new(
                py,
                [
                    PyBytes::new(py, &blob).into_any(),
                    PyList::new(py, names)?.into_any(),
                ],
            )?);
        }
        Ok((PyList::new(py, gone)?, PyList::new(py, out)?))
    }
}

/// The names `git check-attr -z filter` gives a value other than `unspecified` or `unset`.
#[pyfunction]
pub fn snapshot_attributes<'py>(py: Python<'py>, stdout: &[u8]) -> PyResult<Bound<'py, PySet>> {
    PySet::new(py, attributes(stdout))
}

pub fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add(
        "SNAPSHOT_LFS_POINTER",
        PyBytes::new(module.py(), LFS_POINTER),
    )
}

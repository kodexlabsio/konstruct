//! `konstruct._core.glossary_read`: the terms of glossary files, for the build.

use pyo3::prelude::*;

use super::{Existing, Glossary};

/// A term of a glossary, ready to become a definition.
#[pyclass(frozen, name = "GlossaryTerm", module = "konstruct.semantics.glossary")]
pub struct GlossaryTerm {
    #[pyo3(get)]
    name: String,
    /// Its description, definition and formula, as one text.
    #[pyo3(get)]
    text: String,
    #[pyo3(get)]
    path: String,
    #[pyo3(get)]
    line: usize,
    #[pyo3(get)]
    synonyms: Vec<String>,
    #[pyo3(get)]
    uses: Vec<String>,
}

/// What reading glossary files gave: the terms, the problems and, for each file, how many
/// entries it held and how many terms were kept.
#[pyclass(frozen, name = "GlossaryRead", module = "konstruct.semantics.glossary")]
pub struct GlossaryRead {
    #[pyo3(get)]
    terms: Py<pyo3::types::PyList>,
    #[pyo3(get)]
    problems: Vec<String>,
    #[pyo3(get)]
    counts: Vec<(usize, usize)>,
}

/// Reads glossary files, given as (path, bytes), against the terms `definitions.yml` already
/// defines, given as (name, synonyms, where).
#[pyfunction]
pub(crate) fn glossary_read(
    py: Python<'_>,
    files: Vec<(String, Vec<u8>)>,
    existing: Vec<(String, Vec<String>, String)>,
) -> PyResult<GlossaryRead> {
    let existing: Vec<Existing> = existing
        .into_iter()
        .map(|(name, synonyms, location)| Existing {
            name,
            synonyms,
            location,
        })
        .collect();
    let Glossary {
        terms,
        problems,
        counts,
    } = py.detach(|| super::read(&files, &existing));
    let terms = terms
        .into_iter()
        .map(|t| {
            Py::new(
                py,
                GlossaryTerm {
                    name: t.name,
                    text: t.text,
                    path: t.path,
                    line: t.line,
                    synonyms: t.synonyms,
                    uses: t.uses,
                },
            )
        })
        .collect::<PyResult<Vec<_>>>()?;
    Ok(GlossaryRead {
        terms: pyo3::types::PyList::new(py, terms)?.unbind(),
        problems,
        counts,
    })
}

/// The node id suffix of a name (`Customer lifetime value` is `customer_lifetime_value`): the one
/// implementation, which `konstruct.semantics.definitions.slug` calls.
#[pyfunction]
pub(crate) fn glossary_slug(name: &str) -> String {
    super::slug(name)
}

/// Adds what the glossary reader knows to the module: the extensions of its files and the
/// largest file it reads.
pub(crate) fn add_constants(module: &Bound<'_, pyo3::types::PyModule>) -> PyResult<()> {
    module.add(
        "GLOSSARY_EXTENSIONS",
        super::EXTENSIONS
            .iter()
            .map(|(e, _)| *e)
            .collect::<Vec<_>>(),
    )?;
    module.add("GLOSSARY_MAX_BYTES", super::MAX_BYTES)
}

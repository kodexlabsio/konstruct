//! `Formulas`: the composed formulas of one graph's columns, by digest.
//!
//! A column's digest covers everything its composed formula depends on: the dialect, its
//! expression and each edge to the columns it is derived from, with their own digests, and for a
//! source column, its relation's full name and its name. Two graphs give a column the same digest
//! exactly when its formula's whole way to source is the same, and a column renamed, or one that
//! only passes another on, keeps its input's. The text, with full relation names, is composed only
//! when asked for ([`Formulas::word`]).

use std::collections::HashSet;

use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};

use super::compact::utf8;
use super::text::{is_bare, sha256_hex};
use crate::model::{Graph, Node};
use crate::python::{key, string};
use crate::write::string as json_string;

/// The edges a column is derived from.
const DERIVED: &str = "derived_from";

/// One edge a column is derived from: where it goes and what it says, in the order digests read
/// them (by target).
struct Derived<'py> {
    target: Bound<'py, PyString>,
    attrs: Bound<'py, PyAny>,
}

/// The composed formulas of one graph's columns, by digest (see the module's documentation).
#[pyclass(frozen, module = "konstruct.semantics.world_facts")]
pub struct Formulas {
    graph: Py<Graph>,
    explainer: Py<PyAny>,
    digests: Py<PyDict>,
    labels: Py<PyDict>,
    dialect: Option<Py<PyString>>,
}

impl Formulas {
    /// The formulas of `graph`, whose text `explainer` composes.
    pub(super) fn made(graph: &Bound<'_, Graph>, explainer: Bound<'_, PyAny>) -> PyResult<Self> {
        let py = graph.py();
        let dialect = graph
            .getattr("meta")?
            .cast_into::<PyDict>()?
            .get_item("dialect")?
            .and_then(|d| d.cast_into::<PyString>().ok())
            .map(Bound::unbind);
        Ok(Self {
            graph: graph.clone().unbind(),
            explainer: explainer.unbind(),
            digests: PyDict::new(py).unbind(),
            labels: PyDict::new(py).unbind(),
            dialect,
        })
    }
}

#[pymethods]
impl Formulas {
    #[new]
    #[pyo3(signature = (graph, explainer=None))]
    fn new(
        py: Python<'_>,
        graph: &Bound<'_, Graph>,
        explainer: Option<Bound<'_, PyAny>>,
    ) -> PyResult<Self> {
        let explainer = match explainer {
            Some(explainer) => explainer,
            None => {
                let kwargs = PyDict::new(py);
                kwargs.set_item("qualified", true)?;
                py.import("konstruct.analysis.explain")?
                    .getattr("Explainer")?
                    .call((graph,), Some(&kwargs))?
            }
        };
        Self::made(graph, explainer)
    }

    /// The graph whose columns these are.
    #[getter]
    fn graph(&self, py: Python<'_>) -> Py<Graph> {
        self.graph.clone_ref(py)
    }

    /// What composes a column's text (:class:`konstruct.analysis.explain.Explainer`).
    #[getter]
    fn explainer(&self, py: Python<'_>) -> Py<PyAny> {
        self.explainer.clone_ref(py)
    }

    /// The digest of each column made so far, by the column's id.
    #[getter]
    fn digests(&self, py: Python<'_>) -> Py<PyDict> {
        self.digests.clone_ref(py)
    }

    /// The column each property label of the world stood for: a label can name more than one
    /// column of the graph (a model and the source it reads).
    #[getter]
    pub(super) fn labels(&self, py: Python<'_>) -> Py<PyDict> {
        self.labels.clone_ref(py)
    }

    /// The dialect the expressions are read in, which is part of what they mean.
    #[getter]
    pub(super) fn dialect(&self, py: Python<'_>) -> Option<Py<PyString>> {
        self.dialect.as_ref().map(|d| d.clone_ref(py))
    }

    /// Adds `column`'s composed formula to `texts` under its digest.
    pub(super) fn word(&self, column: &Bound<'_, Node>, texts: &Bound<'_, PyDict>) -> PyResult<()> {
        let digest = self.digest(column)?;
        if texts.contains(&digest)? {
            return Ok(());
        }
        if let Some(text) = self.formula(column)? {
            texts.set_item(digest, text)?;
        }
        Ok(())
    }

    /// :meth:`word` for the property column a world called `label`, when it had one.
    fn text(
        &self,
        py: Python<'_>,
        label: &Bound<'_, PyAny>,
        texts: &Bound<'_, PyDict>,
    ) -> PyResult<()> {
        if let Some(column) = self.labels.bind(py).get_item(label)? {
            self.word(column.cast::<Node>()?, texts)?;
        }
        Ok(())
    }

    /// The digest of `column`'s formula, made with its inputs' where they are not yet.
    pub(super) fn digest<'py>(&self, column: &Bound<'py, Node>) -> PyResult<Bound<'py, PyAny>> {
        let py = column.py();
        let graph = self.graph.bind(py).get();
        let digests = self.digests.bind(py);
        // Depth first without recursion: a column's digest is made once its inputs' are.
        let mut pending = vec![(column.clone(), false)];
        let mut visiting: HashSet<String> = HashSet::new();
        while let Some((node, ready)) = pending.pop() {
            let id = node.borrow().id.bind(py).clone();
            if digests.contains(&id)? {
                continue;
            }
            let edges = derived(graph, &id)?;
            if !ready {
                let name = key(id.cast::<PyString>()?)?.into_owned();
                if !visiting.insert(name) {
                    continue;
                }
                pending.push((node, true));
                // A column on a cycle back to one being visited stands in by its id.
                for edge in &edges {
                    let Some(input) = graph.node(py, &edge.target)? else {
                        continue;
                    };
                    if !digests.contains(&edge.target)? && !visiting.contains(&*key(&edge.target)?)
                    {
                        pending.push((input.into_bound(py), false));
                    }
                }
                continue;
            }
            let expression = node
                .borrow()
                .attrs
                .bind(py)
                .cast::<PyDict>()?
                .get_item("expression")?
                .unwrap_or_else(|| py.None().into_bound(py));
            let passes = expression.is_none()
                || expression
                    .cast::<PyString>()
                    .is_ok_and(|e| e.to_str().is_ok_and(is_bare));
            if passes
                && let [only] = edges.as_slice()
                && let Some(input) = digests.get_item(&only.target)?
            {
                // A column that only passes another on is that one.
                digests.set_item(&id, input)?;
                continue;
            }
            let digest = self.hash(&node, &expression, &edges)?;
            digests.set_item(&id, digest)?;
        }
        digests
            .get_item(column.borrow().id.bind(py))?
            .ok_or_else(|| PyTypeError::new_err("a column with no digest"))
    }
}

impl Formulas {
    /// The digest of one column whose inputs have theirs: the SHA-256 of the compact JSON of
    /// `[dialect, expression, [[input digest or id, [[key, str(value)], ...]], ...]` and, for a
    /// source column, its relation and its name.
    fn hash(
        &self,
        node: &Bound<'_, Node>,
        expression: &Bound<'_, PyAny>,
        edges: &[Derived<'_>],
    ) -> PyResult<String> {
        let py = node.py();
        let graph = self.graph.bind(py).get();
        let digests = self.digests.bind(py);
        let this = node.borrow();
        let mut out = Vec::with_capacity(256);
        out.push(b'[');
        match &self.dialect {
            Some(dialect) => json_string(&mut out, utf8(dialect.bind(py))?.as_bytes()),
            None => out.extend_from_slice(b"null"),
        }
        out.push(b',');
        let mut plain = true;
        if expression.is_none() {
            out.extend_from_slice(b"null");
        } else if let Ok(text) = expression.cast::<PyString>() {
            json_string(&mut out, utf8(text)?.as_bytes());
        } else {
            plain = false;
        }
        out.extend_from_slice(b",[");
        for (at, edge) in edges.iter().enumerate() {
            if at > 0 {
                out.push(b',');
            }
            out.push(b'[');
            let input = digests
                .get_item(&edge.target)?
                .unwrap_or_else(|| edge.target.clone().into_any());
            json_string(&mut out, utf8(input.cast::<PyString>()?)?.as_bytes());
            out.extend_from_slice(b",[");
            let attrs = edge.attrs.cast::<PyDict>()?;
            let mut pairs = Vec::with_capacity(attrs.len());
            for (name, value) in attrs.iter() {
                let name = name
                    .cast_into::<PyString>()
                    .map_err(|_| PyTypeError::new_err("an edge's attribute names are text"))?;
                pairs.push((utf8(&name)?.to_owned(), value.str()?));
            }
            pairs.sort_by(|a, b| a.0.cmp(&b.0));
            for (at, (name, value)) in pairs.iter().enumerate() {
                if at > 0 {
                    out.push(b',');
                }
                out.push(b'[');
                json_string(&mut out, name.as_bytes());
                out.push(b',');
                json_string(&mut out, utf8(value)?.as_bytes());
                out.push(b']');
            }
            out.extend_from_slice(b"]]");
        }
        out.push(b']');
        if edges.is_empty() {
            out.push(b',');
            let parent = graph.parent(py, &this)?;
            let relation = match &parent {
                Some(parent) => {
                    let parent = parent.bind(py).borrow();
                    let relation = parent.relation.bind(py);
                    if relation.is_truthy()? {
                        relation.clone()
                    } else {
                        parent.id.bind(py).clone()
                    }
                }
                None => PyString::new(py, "").into_any(),
            };
            let name = this.name.bind(py);
            match (relation.cast::<PyString>(), name.cast::<PyString>()) {
                (Ok(relation), Ok(name)) => {
                    json_string(&mut out, utf8(relation)?.as_bytes());
                    out.push(b',');
                    json_string(&mut out, utf8(name)?.as_bytes());
                }
                _ => plain = false,
            }
        }
        out.push(b']');
        if plain {
            return Ok(sha256_hex(&out));
        }
        // An expression, a relation or a name that is not text is written as JSON writes it.
        let text = self.written(node, expression, edges)?;
        Ok(sha256_hex(text.as_bytes()))
    }

    /// The same document made as Python values and written by `konstruct.core.jsonio`, for the
    /// values that are not text.
    fn written(
        &self,
        node: &Bound<'_, Node>,
        expression: &Bound<'_, PyAny>,
        edges: &[Derived<'_>],
    ) -> PyResult<String> {
        let py = node.py();
        let graph = self.graph.bind(py).get();
        let digests = self.digests.bind(py);
        let this = node.borrow();
        let inputs = PyList::empty(py);
        for edge in edges {
            let input = digests
                .get_item(&edge.target)?
                .unwrap_or_else(|| edge.target.clone().into_any());
            let pairs = PyList::empty(py);
            for (name, value) in edge.attrs.cast::<PyDict>()?.iter() {
                pairs.append((name, value.str()?))?;
            }
            pairs.sort()?;
            inputs.append((input, pairs))?;
        }
        let parts = PyList::new(
            py,
            [
                self.dialect.as_ref().map_or_else(
                    || py.None().into_bound(py),
                    |d| d.bind(py).clone().into_any(),
                ),
                expression.clone(),
                inputs.into_any(),
            ],
        )?;
        if edges.is_empty() {
            let relation = match graph.parent(py, &this)? {
                Some(parent) => {
                    let parent = parent.bind(py).borrow();
                    if parent.relation.bind(py).is_truthy()? {
                        parent.relation.bind(py).clone()
                    } else {
                        parent.id.bind(py).clone()
                    }
                }
                None => PyString::new(py, "").into_any(),
            };
            parts.append(relation)?;
            parts.append(this.name.bind(py))?;
        }
        let kwargs = PyDict::new(py);
        kwargs.set_item("default", py.get_type::<PyString>())?;
        py.import("konstruct.core.jsonio")?
            .getattr("dumps")?
            .call((parts,), Some(&kwargs))?
            .extract()
    }

    /// A column's formula composed down to source, with full relation names; for a column that
    /// only passes another on, the formula of the column it passes on, and at the end of that, the
    /// source column itself.
    fn formula<'py>(&self, column: &Bound<'py, Node>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let py = column.py();
        let graph = self.graph.bind(py).get();
        let mut column = column.clone();
        let mut seen: HashSet<String> = HashSet::new();
        loop {
            let this = column.borrow();
            let id = this.id.bind(py).clone();
            let has_expression = this
                .attrs
                .bind(py)
                .cast::<PyDict>()?
                .contains("expression")?;
            if has_expression || !seen.insert(key(id.cast::<PyString>()?)?.into_owned()) {
                break;
            }
            let upstream =
                graph.adjacent(py, &id, Some(&PyString::new(py, DERIVED).into_any()), true)?;
            let input = match upstream.as_slice() {
                [only] => graph.node(py, only.bind(py).borrow().target.bind(py))?,
                _ => None,
            };
            let Some(input) = input else {
                if !upstream.is_empty() {
                    return Ok(None);
                }
                let found = match graph.parent(py, &this)? {
                    Some(parent) => {
                        let parent = parent.bind(py);
                        let relation = parent.borrow().relation.bind(py).clone();
                        let head = if relation.is_truthy()? {
                            relation
                        } else {
                            graph.label_of(py, parent)?
                        };
                        let joined = format!(
                            "{}.{}",
                            key(&head.str()?)?,
                            key(&this.name.bind(py).str()?)?
                        );
                        string(py, &joined)?.into_any()
                    }
                    None => id,
                };
                return Ok(Some(found));
            };
            drop(this);
            column = input.into_bound(py);
        }
        let composed = self
            .explainer
            .bind(py)
            .call_method1("composed_text", (&column,))?;
        Ok(if composed.is_none() {
            None
        } else {
            Some(composed)
        })
    }
}

/// The edges `id` is derived from, by their target (edges to one target stay in the order they
/// were added).
fn derived<'py>(graph: &Graph, id: &Bound<'py, PyAny>) -> PyResult<Vec<Derived<'py>>> {
    let py = id.py();
    let kind = PyString::new(py, DERIVED).into_any();
    let mut edges = Vec::new();
    for edge in graph.adjacent(py, id, Some(&kind), true)? {
        let edge = edge.bind(py).borrow();
        edges.push((
            edge.target.bind(py).clone().cast_into::<PyString>()?,
            edge.attrs.bind(py).clone(),
        ));
    }
    // Compared as Python compares text: by code point, which a key keeps in order.
    let mut keyed = Vec::with_capacity(edges.len());
    for (target, attrs) in edges {
        keyed.push((key(&target)?.into_owned(), Derived { target, attrs }));
    }
    keyed.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(keyed.into_iter().map(|(_, edge)| edge).collect())
}

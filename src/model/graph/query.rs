//! The questions of `konstruct.analysis.query`, answered over the graph itself: impact, trace,
//! path, search, describe, define, list and the free-text query.
//!
//! The answers are the Python dataclasses of that module (`Item`, `Walk`, `Description` and the
//! rest), which stay its public names and carry its text and `to_dict`; this module fills them.
//! It reads the graph's nodes and its native index directly, so a walk makes no `Step` objects and
//! asks no Python function a question per node: an `Item` is made with its fields set at once,
//! which is what the dataclass's `__init__` would do, 19 `object.__setattr__` calls cheaper.

use std::collections::{BTreeMap, BTreeSet, HashSet};

use pyo3::exceptions::{PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyFloat, PyList, PyString};

use crate::difflib;
use crate::graph::{EdgeKind, Flow, Visit};
use crate::python::SearchIndex as PySearchIndex;
use crate::search::{Document, Standing};

use super::{Edge, Step};
use super::{
    Graph, Node, RELATION_KINDS, Traversal, TraversalEdges, attr_get, key, kind_is, lowered,
    required, string, text,
};

/// The names of an `Item`'s fields, in the order the dataclass declares them.
const FIELDS: [&str; 19] = [
    "id",
    "kind",
    "label",
    "name",
    "relation_kind",
    "path",
    "data_type",
    "description",
    "depth",
    "via",
    "transform",
    "verified",
    "role",
    "command",
    "through",
    "direction",
    "score",
    "matched",
    "status",
];
const ID: usize = 0;
const KIND: usize = 1;
const LABEL: usize = 2;
const NAME: usize = 3;
const RELATION_KIND: usize = 4;
const PATH: usize = 5;
const DATA_TYPE: usize = 6;
const DESCRIPTION: usize = 7;
const DEPTH: usize = 8;
const VIA: usize = 9;
/// Where in `Item`'s fields the edge attributes it reports go, in the order of
/// `Classes::attributes`.
const EDGE_FIELDS: [usize; 4] = [10, 11, 12, 13];
const THROUGH: usize = 14;
const DIRECTION: usize = 15;
const SCORE: usize = 16;
const STATUS: usize = 18;

/// The words of a question that ask what a change breaks.
const DOWNSTREAM_WORDS: [&str; 15] = [
    "impact",
    "break",
    "breaks",
    "affect",
    "affects",
    "affected",
    "downstream",
    "depend",
    "depends",
    "dependants",
    "dependents",
    "change",
    "rename",
    "drop",
    "remove",
];
/// The words of a question that ask where something comes from.
const UPSTREAM_WORDS: [&str; 12] = [
    "upstream",
    "source",
    "sources",
    "lineage",
    "derived",
    "origin",
    "come",
    "comes",
    "trace",
    "built",
    "calculated",
    "computed",
];

/// The most edges a question's neighbourhood lists neighbours for.
const NEIGHBOURS: usize = 60;

/// The classes of `konstruct.analysis.query` that the answers are made of, found when first
/// needed: that module imports this one's functions, so they are not found when it is loaded.
struct Classes {
    item: Py<PyAny>,
    walk: Py<PyAny>,
    path_result: Py<PyAny>,
    search_result: Py<PyAny>,
    description: Py<PyAny>,
    term_definition: Py<PyAny>,
    definitions: Py<PyAny>,
    listing: Py<PyAny>,
    edge_item: Py<PyAny>,
    query_result: Py<PyAny>,
    query_error: Py<PyAny>,
    /// `object.__new__`, which makes an `Item` without running its `__init__`.
    object_new: Py<PyAny>,
    fields: Vec<Py<PyString>>,
    /// The attributes of an edge or a node an item reads: transform, verified, role, command, via,
    /// status.
    attributes: Vec<Py<PyString>>,
}

static CLASSES: PyOnceLock<Classes> = PyOnceLock::new();

fn classes(py: Python<'_>) -> PyResult<&'static Classes> {
    CLASSES.get_or_try_init(py, || {
        let module = py.import("konstruct.analysis.query")?;
        let class = |name: &str| module.getattr(name).map(Bound::unbind);
        Ok(Classes {
            item: class("Item")?,
            walk: class("Walk")?,
            path_result: class("PathResult")?,
            search_result: class("SearchResult")?,
            description: class("Description")?,
            term_definition: class("TermDefinition")?,
            definitions: class("Definitions")?,
            listing: class("Listing")?,
            edge_item: class("EdgeItem")?,
            query_result: class("QueryResult")?,
            query_error: class("QueryError")?,
            object_new: py
                .import("builtins")?
                .getattr("object")?
                .getattr("__new__")?
                .unbind(),
            attributes: ["transform", "verified", "role", "command", "via", "status"]
                .iter()
                .map(|name| PyString::intern(py, name).unbind())
                .collect(),
            fields: FIELDS
                .iter()
                .map(|f| PyString::intern(py, f).unbind())
                .collect(),
        })
    })
}

/// A node reached by a walk, with how.
struct Reach<'py> {
    node: Bound<'py, Node>,
    depth: Bound<'py, PyAny>,
    via: Option<Bound<'py, Edge>>,
    /// The id of the node it was reached from, or None.
    previous: Bound<'py, PyAny>,
}

/// A question being asked of one graph.
struct Ask<'a, 'py> {
    py: Python<'py>,
    handle: &'a Bound<'py, Graph>,
    graph: &'a Graph,
    classes: &'static Classes,
    none: Bound<'py, PyAny>,
    /// The labels of relations made so far, by the relation's address: a relation's columns are
    /// labelled with its label, which is made once for all of them.
    labels: std::cell::RefCell<std::collections::HashMap<usize, Bound<'py, PyAny>>>,
}

/// A string as Python and the indexes name it: the text of `value` when it is a `str`.
fn text_of(value: &Bound<'_, PyAny>) -> PyResult<String> {
    match value.cast::<PyString>() {
        Ok(string) => Ok(key(string)?.into_owned()),
        Err(_) => Ok(key(&value.str()?)?.into_owned()),
    }
}

/// `value.lower()`, as the text the indexes take.
fn lower_text(value: &Bound<'_, PyAny>) -> PyResult<String> {
    if let Ok(string) = value.cast::<PyString>()
        && let Ok(utf8) = string.to_str()
        && utf8.is_ascii()
    {
        return Ok(utf8.to_ascii_lowercase());
    }
    Ok(lowered(value)?.1)
}

/// What `attrs` holds under `name`, an interned string, or None.
fn attribute<'py>(
    attrs: &Bound<'py, PyAny>,
    name: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if attrs.is_exact_instance_of::<PyDict>() {
        return attrs.cast::<PyDict>()?.get_item(name);
    }
    attr_get(attrs, name.to_str()?)
}

/// `attrs.get(name, default)`.
fn get_or<'py>(
    attrs: &Bound<'py, PyAny>,
    name: &str,
    default: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    if attrs.is_exact_instance_of::<PyDict>() {
        return Ok(attrs
            .cast::<PyDict>()?
            .get_item(name)?
            .unwrap_or_else(|| default.clone()));
    }
    attrs.call_method1(pyo3::intern!(attrs.py(), "get"), (name, default))
}

/// The words of `text` that are runs of the letters a to z and digits.
fn tokens(text: &str) -> Vec<&str> {
    text.split(|c: char| !(c.is_ascii_lowercase() || c.is_ascii_digit()))
        .filter(|word| !word.is_empty())
        .collect()
}

/// How a term's status orders it among the terms that match: approved first, retired last.
fn status_rank(status: &Bound<'_, PyAny>) -> PyResult<u8> {
    Ok(match &*status.str()?.to_cow()? {
        "approved" => 0,
        "agreed" => 1,
        "draft" => 2,
        "retired" => 3,
        _ => 9,
    })
}

/// A Python list of `items`.
fn list_of<'py, T: IntoPyObject<'py>>(
    py: Python<'py>,
    items: impl IntoIterator<Item = T>,
) -> PyResult<Bound<'py, PyList>> {
    let list = PyList::empty(py);
    for item in items {
        list.append(item)?;
    }
    Ok(list)
}

/// `list(value)`.
fn to_list<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyList>> {
    let list = PyList::empty(value.py());
    for item in value.try_iter()? {
        list.append(item?)?;
    }
    Ok(list)
}

/// The names of terms, as Python objects.
type Names<'py> = Vec<Bound<'py, PyAny>>;

impl<'a, 'py> Ask<'a, 'py> {
    fn new(handle: &'a Bound<'py, Graph>) -> PyResult<Self> {
        let py = handle.py();
        Ok(Self {
            py,
            handle,
            graph: handle.get(),
            classes: classes(py)?,
            none: py.None().into_bound(py),
            labels: std::cell::RefCell::default(),
        })
    }

    /// The graph's nodes by kind, made once for as long as its nodes are as they are.
    fn kinds(&self) -> PyResult<Bound<'py, NodeKinds>> {
        let options = PyDict::new(self.py);
        options.set_item("basis", "nodes")?;
        Ok(self
            .handle
            .call_method(
                pyo3::intern!(self.py, "indexed"),
                ("kinds", self.py.get_type::<NodeKinds>()),
                Some(&options),
            )?
            .cast_into::<NodeKinds>()?)
    }

    fn python(&self, id: &str) -> PyResult<Bound<'py, PyString>> {
        string(self.py, id)
    }

    fn node(&self, id: &str) -> PyResult<Option<Bound<'py, Node>>> {
        Ok(self
            .graph
            .node(self.py, self.python(id)?.as_any())?
            .map(|node| node.into_bound(self.py)))
    }

    /// `graph.nodes[id]`.
    fn node_required(&self, id: &str) -> PyResult<Bound<'py, Node>> {
        self.node(id)?
            .ok_or_else(|| PyKeyError::new_err(self.python(id).map(Bound::unbind).ok()))
    }

    fn label(&self, node: &Bound<'py, Node>) -> PyResult<Bound<'py, PyAny>> {
        self.graph.label_of(self.py, node)
    }

    /// The label of the column `name` of `parent`: the relation's label, a dot and the name.
    fn column_label(
        &self,
        parent: &Bound<'py, Node>,
        name: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let known = self
            .labels
            .borrow()
            .get(&(parent.as_ptr() as usize))
            .cloned();
        let relation = match known {
            Some(label) => label,
            None => {
                let label = self.label(parent)?;
                self.labels
                    .borrow_mut()
                    .insert(parent.as_ptr() as usize, label.clone());
                label
            }
        };
        if let (Ok(relation), Ok(name)) = (relation.cast::<PyString>(), name.cast::<PyString>())
            && let (Ok(relation), Ok(name)) = (relation.to_str(), name.to_str())
        {
            return Ok(PyString::new(self.py, &format!("{relation}.{name}")).into_any());
        }
        relation.add(".")?.add(name)
    }

    fn label_text(&self, node: &Bound<'py, Node>) -> PyResult<String> {
        text_of(&self.label(node)?)
    }

    fn id_of(&self, node: &Bound<'py, Node>) -> PyResult<String> {
        Ok(required(self.py, &node.borrow().id, "a node's id")?.into_owned())
    }

    fn kind_of(&self, node: &Bound<'py, Node>) -> String {
        text(self.py, &node.borrow().kind)
            .map(std::borrow::Cow::into_owned)
            .unwrap_or_default()
    }

    fn traversal(&self) -> PyResult<Py<Traversal>> {
        self.graph.traversal(self.py)
    }

    /// The edge `ordinal` of the index, as an object.
    fn edge(&self, traversal: &Traversal, ordinal: u32) -> PyResult<Bound<'py, Edge>> {
        match &traversal.edges {
            TraversalEdges::File(file) => file.edge(self.py, ordinal),
            TraversalEdges::Made(edges) => Ok(edges[ordinal as usize].bind(self.py).clone()),
        }
    }

    /// The ids at the other end of the edges of `kind` that arrive at (or leave) `id`.
    fn ends(
        &self,
        traversal: &Traversal,
        id: &str,
        kind: EdgeKind,
        arriving: bool,
    ) -> Vec<(u32, String)> {
        let core = &traversal.core;
        let Some(ordinal) = core.ordinal(id) else {
            return Vec::new();
        };
        let edges = if arriving {
            core.incoming(ordinal)
        } else {
            core.outgoing(ordinal)
        };
        edges
            .iter()
            .filter_map(|&e| {
                let edge = core.edge(e);
                (edge.kind == kind).then(|| {
                    let end = if arriving { edge.source } else { edge.target };
                    (e, core.id(end).to_owned())
                })
            })
            .collect()
    }

    fn query_error(
        &self,
        message: String,
        suggestions: Option<Vec<Bound<'py, PyAny>>>,
        hint: Option<String>,
    ) -> PyErr {
        let made = (|| {
            let kwargs = PyDict::new(self.py);
            if let Some(suggestions) = suggestions {
                kwargs.set_item("suggestions", list_of(self.py, suggestions)?)?;
            }
            // The text was made from keys, so a lone surrogate in it is escaped: it is
            // given back as the string it was.
            if let Some(hint) = hint {
                kwargs.set_item("hint", string(self.py, &hint)?)?;
            }
            self.classes
                .query_error
                .bind(self.py)
                .call((string(self.py, &message)?,), Some(&kwargs))
        })();
        match made {
            Ok(error) => PyErr::from_value(error),
            Err(error) => error,
        }
    }

    // Items

    /// `query.item`: `node` as a result, with how a walk reached it and the fields in `extra`.
    fn item(
        &self,
        node: &Bound<'py, Node>,
        reach: Option<(&Bound<'py, PyAny>, Option<&Bound<'py, Edge>>)>,
        extra: &[(usize, Bound<'py, PyAny>)],
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        let mut values: [Bound<'py, PyAny>; 19] = std::array::from_fn(|_| self.none.clone());
        {
            let this = node.borrow();
            values[ID] = this.id.bind(py).clone();
            values[KIND] = this.kind.bind(py).clone();
            values[NAME] = this.name.bind(py).clone();
            values[DATA_TYPE] = this.data_type.bind(py).clone();
            values[DESCRIPTION] = this.description.bind(py).clone();
            if kind_is(py, &this, "column") {
                let parent = self.graph.parent(py, &this)?;
                values[LABEL] = match &parent {
                    Some(parent) => {
                        let parent = parent.bind(py);
                        let in_column = {
                            let held = parent.borrow();
                            values[RELATION_KIND] = held.kind.bind(py).clone();
                            values[PATH] = held.path.bind(py).clone();
                            kind_is(py, &held, "column")
                        };
                        // A column in a column is labelled as `Graph.label` labels it.
                        if in_column {
                            self.label(node)?
                        } else {
                            self.column_label(parent, this.name.bind(py))?
                        }
                    }
                    None => this.name.bind(py).clone(),
                };
            } else {
                values[PATH] = this.path.bind(py).clone();
                values[LABEL] = self.label(node)?;
            }
            if kind_is(py, &this, "term")
                && let Some(status) =
                    attribute(this.attrs.bind(py), self.classes.attributes[5].bind(py))?
            {
                values[STATUS] = status;
            }
        }
        if let Some((depth, via)) = reach {
            values[DEPTH] = depth.clone();
            if let Some(via) = via {
                let edge = via.borrow();
                values[VIA] = edge.kind.bind(py).clone();
                let attrs = edge.attrs.bind(py);
                for (index, name) in EDGE_FIELDS.iter().zip(&self.classes.attributes) {
                    if let Some(found) = attribute(attrs, name.bind(py))? {
                        values[*index] = found;
                    }
                }
                if let Some(task) = attribute(attrs, self.classes.attributes[4].bind(py))?
                    && task.is_truthy()?
                {
                    values[THROUGH] = match self.graph.nodes.bind(py).get_item(&task)? {
                        Some(known) => self.label(&known.cast_into::<Node>()?)?,
                        None => task,
                    };
                }
            }
        }
        for (index, value) in extra {
            values[*index] = value.clone();
        }
        let item = self
            .classes
            .object_new
            .bind(py)
            .call1((self.classes.item.bind(py),))?;
        let fields = item
            .getattr(pyo3::intern!(py, "__dict__"))?
            .cast_into::<PyDict>()?;
        // Every field is set, as the dataclass's own `__init__` sets them, so `vars(item)` agrees.
        for (name, value) in self.classes.fields.iter().zip(values) {
            fields.set_item(name, value)?;
        }
        Ok(item)
    }

    fn items(&self, nodes: &[Bound<'py, Node>]) -> PyResult<Vec<Bound<'py, PyAny>>> {
        nodes
            .iter()
            .map(|node| self.item(node, None, &[]))
            .collect()
    }

    // Names

    /// `resolve_one`: the one node `reference` names.
    fn resolve_one(&self, reference: &Bound<'py, PyString>) -> PyResult<Bound<'py, Node>> {
        let found = self.graph.resolve(self.py, reference)?;
        match found.len() {
            0 => {
                let hints = self.suggest(reference, 3)?;
                let suffix = if hints.is_empty() {
                    String::new()
                } else {
                    let labels: Vec<String> = hints.iter().map(text_of).collect::<PyResult<_>>()?;
                    format!("; did you mean {}?", labels.join(", "))
                };
                let lower = lower_text(reference)?;
                let words = tokens(&lower).join(" ");
                let words = if words.is_empty() {
                    text_of(reference)?
                } else {
                    words
                };
                Err(self.query_error(
                    format!(
                        "nothing in the graph matches {}{suffix}",
                        text_of(reference.repr()?.as_any())?
                    ),
                    Some(hints),
                    Some(format!("`konstruct search {words}`")),
                ))
            }
            1 => Ok(found.get_item(0)?.cast_into::<Node>()?),
            _ => {
                let mut options = Vec::new();
                for node in found.iter().take(10) {
                    options.push(text_of(
                        &node.cast_into::<Node>()?.borrow().id.bind(self.py).clone(),
                    )?);
                }
                Err(self.query_error(
                    format!(
                        "{} is ambiguous; use one of: {}",
                        text_of(reference.repr()?.as_any())?,
                        options.join(", ")
                    ),
                    None,
                    None,
                ))
            }
        }
    }

    /// Names `reference` may have meant, closest first.
    fn suggest(
        &self,
        reference: &Bound<'py, PyString>,
        limit: i64,
    ) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let py = self.py;
        let needle = lower_text(&reference.call_method0(pyo3::intern!(py, "strip"))?)?;
        let mut found: Vec<Bound<'py, PyAny>> = Vec::new();
        for (node, _) in self.scored(reference, 10, None)? {
            found.push(self.label(&node)?);
        }
        if limit <= 0 {
            return Err(PyValueError::new_err(format!("n must be > 0: {limit}")));
        }
        let limit = usize::try_from(limit).unwrap_or(usize::MAX);
        // The relations by lower-case label: a label that comes twice keeps its first place and
        // its last relation, as a dict does.
        let mut names: Vec<String> = Vec::new();
        let mut relations: Vec<Bound<'py, Node>> = Vec::new();
        let mut place: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
        for node in &self.kinds()?.get().relations {
            let node = node.bind(py).clone();
            let name = lower_text(&self.label(&node)?)?;
            match place.get(&name) {
                Some(&at) => relations[at] = node,
                None => {
                    place.insert(name.clone(), names.len());
                    names.push(name);
                    relations.push(node);
                }
            }
        }
        let (head, dotted, tail) = match needle.rfind('.') {
            Some(at) => (&needle[..at], true, &needle[at + 1..]),
            None => (&needle[..], false, ""),
        };
        let candidates: Vec<&str> = names.iter().map(String::as_str).collect();
        for matched in difflib::close_matches(head, &candidates, limit, 0.6) {
            let relation = &relations[matched];
            if dotted {
                let relation_id = relation.borrow().id.clone_ref(py);
                let mut columns: Vec<(String, Bound<'py, PyAny>)> = Vec::new();
                let mut at: std::collections::HashMap<String, usize> =
                    std::collections::HashMap::new();
                for column in self.graph.columns(py, relation_id.bind(py))? {
                    let column = column.into_bound(py);
                    let name = lower_text(column.borrow().name.bind(py))?;
                    let label = self.label(&column)?;
                    match at.get(&name) {
                        Some(&i) => columns[i].1 = label,
                        None => {
                            at.insert(name.clone(), columns.len());
                            columns.push((name, label));
                        }
                    }
                }
                let keys: Vec<&str> = columns.iter().map(|(name, _)| name.as_str()).collect();
                for close in difflib::close_matches(tail, &keys, limit, 0.6) {
                    found.push(columns[close].1.clone());
                }
            }
            found.push(self.label(relation)?);
        }
        // Each label once, the first of equal ones, then the closest to what was asked first.
        let mut seen = HashSet::new();
        let mut unique: Vec<(String, Bound<'py, PyAny>)> = Vec::new();
        for label in found {
            let name = text_of(&label)?;
            if seen.insert(name.clone()) {
                unique.push((name, label));
            }
        }
        let mut ranked: Vec<(f64, Bound<'py, PyAny>)> = Vec::with_capacity(unique.len());
        for (name, label) in unique {
            let lower = lower_text(&label)?;
            let _ = name;
            ranked.push((difflib::ratio(&needle, &lower), label));
        }
        ranked.sort_by(|a, b| b.0.total_cmp(&a.0));
        Ok(ranked
            .into_iter()
            .map(|(_, label)| label)
            .take(limit)
            .collect())
    }

    // Search

    /// The nodes that match `text`, best first, each with its score.
    fn scored(
        &self,
        text: &Bound<'py, PyString>,
        limit: i64,
        kinds: Option<&[String]>,
    ) -> PyResult<Vec<(Bound<'py, Node>, f64)>> {
        let py = self.py;
        // Made from the nodes alone, so an edge added or removed keeps it.
        let options = PyDict::new(py);
        options.set_item("basis", "nodes")?;
        let index = self
            .handle
            .call_method(
                pyo3::intern!(py, "indexed"),
                ("search", py.get_type::<NodeSearch>()),
                Some(&options),
            )?
            .cast_into::<NodeSearch>()?;
        let lower = key(&text
            .call_method0(pyo3::intern!(py, "lower"))?
            .cast_into::<PyString>()?)?
        .into_owned();
        let stripped = text.call_method0(pyo3::intern!(py, "strip"))?;
        let needle = key(&stripped
            .call_method0(pyo3::intern!(py, "lower"))?
            .cast_into::<PyString>()?)?
        .into_owned();
        let kinds: Vec<&str> = kinds.unwrap_or(&[]).iter().map(String::as_str).collect();
        let search = index.get();
        let core = search.core.bind(py).get();
        let wanted = usize::try_from(limit).ok();
        let mut found = py.detach(|| core.inner.search(&lower, &needle, wanted, &kinds));
        if limit < 0 {
            // `[:limit]` of every match leaves out the last `-limit` of them.
            let keep = found
                .len()
                .saturating_sub(usize::try_from(-limit).unwrap_or(usize::MAX));
            found.truncate(keep);
        }
        Ok(found
            .into_iter()
            .map(|(ordinal, score)| (search.nodes[ordinal as usize].bind(py).clone(), score))
            .collect())
    }

    // Walks

    /// The visits of a walk as the nodes reached, with how.
    fn reaches(&self, traversal: &Traversal, visits: Vec<Visit>) -> PyResult<Vec<Reach<'py>>> {
        let py = self.py;
        let count = traversal.nodes.len();
        let mut reached = Vec::with_capacity(visits.len());
        for visit in visits {
            let via = match visit.via {
                None => None,
                Some(via) => Some(self.edge(traversal, via)?),
            };
            let previous = match visit.previous {
                None => self.none.clone(),
                Some(previous) if (previous as usize) < count => traversal.nodes[previous as usize]
                    .borrow(py)
                    .id
                    .bind(py)
                    .clone(),
                Some(previous) => string(py, traversal.core.id(previous))?.into_any(),
            };
            reached.push(Reach {
                node: traversal.nodes[visit.node as usize].bind(py).clone(),
                depth: visit.depth.into_pyobject(py)?.into_any(),
                via,
                previous,
            });
        }
        Ok(reached)
    }

    /// The sources of the `defines` edges that arrive at each of `ids`.
    fn defining(&self, traversal: &Traversal, ids: &HashSet<String>) -> BTreeSet<String> {
        let mut sources = BTreeSet::new();
        for id in ids {
            for (_, source) in self.ends(traversal, id, EdgeKind::Defines, true) {
                sources.insert(source);
            }
        }
        sources
    }

    /// `Walk` of `start` and what `reached` of it: everything downstream (impact) or upstream
    /// (trace), grouped by what it is. With `filtered`, a trace of a column also says which
    /// columns join or filter its relation.
    fn walk(
        &self,
        start: &Bound<'py, Node>,
        mut reached: Vec<Reach<'py>>,
        downstream: bool,
        filtered: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        let start_list = self.graph.expand(py, start)?;
        let mut start_ids: HashSet<String> = HashSet::new();
        for id in start_list.iter() {
            start_ids.insert(text_of(&id)?);
        }
        let start_id = self.id_of(start)?;
        let target = self.item(start, None, &[])?;

        let mut order: Vec<(i64, String)> = Vec::with_capacity(reached.len());
        for reach in &reached {
            order.push((reach.depth.extract::<i64>()?, self.id_of(&reach.node)?));
        }
        let mut sorted: Vec<usize> = (0..reached.len()).collect();
        sorted.sort_by(|&a, &b| order[a].cmp(&order[b]));

        let parents = PyDict::new(py);
        let owners = PyDict::new(py);
        let mut columns = Vec::new();
        let mut relations = Vec::new();
        let mut joins_and_filters = Vec::new();
        let mut tests = Vec::new();
        let mut exposures = Vec::new();
        let mut tasks = Vec::new();
        let mut relation_ids: BTreeSet<String> = BTreeSet::new();
        let mut listed: HashSet<String> = HashSet::new();
        for &at in &sorted {
            let reach = &reached[at];
            let id = &order[at].1;
            let node = &reach.node;
            let this = node.borrow();
            let kind = text(py, &this.kind).unwrap_or_default();
            let parent = if this.parent.bind(py).is_truthy()? {
                Some(this.parent.bind(py).clone())
            } else {
                None
            };
            let id_object = this.id.bind(py).clone();
            if !parents.contains(&id_object)? {
                parents.set_item(&id_object, &reach.previous)?;
            }
            if &*kind == "column"
                && let Some(parent) = &parent
            {
                owners.set_item(&id_object, parent)?;
            }
            if start_ids.contains(id) {
                continue;
            }
            let entry = self.item(node, Some((&reach.depth, reach.via.as_ref())), &[])?;
            match &*kind {
                "column" => {
                    columns.push(entry);
                    if let Some(parent) = &parent {
                        let parent = text_of(parent)?;
                        if !start_ids.contains(&parent) {
                            relation_ids.insert(parent);
                        }
                    }
                }
                "test" => tests.push(entry),
                "exposure" => exposures.push(entry),
                "task" | "dag" => tasks.push(entry),
                _ => {
                    let reference = match &reach.via {
                        Some(via) => attr_get(via.borrow().attrs.bind(py), "role")?
                            .map(|role| role.eq("reference"))
                            .transpose()?
                            .unwrap_or(false),
                        None => false,
                    };
                    listed.insert(id.clone());
                    if reference {
                        joins_and_filters.push(entry);
                    } else {
                        relations.push(entry);
                    }
                }
            }
        }
        for relation_id in relation_ids.iter().filter(|id| !listed.contains(*id)) {
            let node = self.node_required(relation_id)?;
            relations.push(self.item(&node, None, &[])?);
        }

        // Business terms bound to the node itself and, downstream, to anything a change reaches.
        let traversal = self.traversal()?;
        let traversal = traversal.get();
        let mut touched: HashSet<String> = start_ids.clone();
        touched.insert(start_id.clone());
        if downstream {
            touched.extend(order.iter().map(|(_, id)| id.clone()));
            touched.extend(relation_ids.iter().cloned());
        }
        let mut terms = Vec::new();
        for term in self.defining(traversal, &touched) {
            terms.push(self.item(&self.node_required(&term)?, None, &[])?);
        }

        // The business entities whose relations the walk reaches, the start's own included.
        let own = if self.kind_of(start) == "column" {
            let parent = start.borrow().parent.bind(py).clone();
            if parent.is_truthy()? {
                text_of(&parent)?
            } else {
                String::new()
            }
        } else {
            start_id.clone()
        };
        let mut relations_touched: BTreeSet<String> = BTreeSet::new();
        relations_touched.insert(own);
        relations_touched.extend(relation_ids.iter().cloned());
        relations_touched.extend(listed.iter().cloned());
        let mut entities: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
        for relation_id in &relations_touched {
            let Some(relation) = self.node(relation_id)? else {
                continue;
            };
            let named = attr_get(relation.borrow().attrs.bind(py), "entities")?;
            if let Some(named) = named
                && named.is_truthy()?
            {
                let label = self.label_text(&relation)?;
                for name in named.try_iter()? {
                    entities
                        .entry(text_of(&name?)?)
                        .or_default()
                        .insert(label.clone());
                }
            }
        }
        let entity_dict = PyDict::new(py);
        for (name, labels) in &entities {
            entity_dict.set_item(
                self.python(name)?,
                list_of(
                    py,
                    labels
                        .iter()
                        .map(|l| self.python(l))
                        .collect::<PyResult<Vec<_>>>()?,
                )?,
            )?;
        }

        let kwargs = PyDict::new(py);
        kwargs.set_item(
            "direction",
            if downstream { "downstream" } else { "upstream" },
        )?;
        kwargs.set_item("target", target)?;
        kwargs.set_item("columns", columns)?;
        kwargs.set_item("relations", relations)?;
        kwargs.set_item("joins_and_filters", joins_and_filters)?;
        kwargs.set_item("tests", tests)?;
        kwargs.set_item("exposures", exposures)?;
        kwargs.set_item("tasks", tasks)?;
        kwargs.set_item("terms", terms)?;
        kwargs.set_item("entities", entity_dict)?;
        kwargs.set_item("parents", parents)?;
        kwargs.set_item("owners", owners)?;
        kwargs.set_item("start", start_list)?;
        if filtered && !downstream && self.kind_of(start) == "column" {
            let parent = start.borrow().parent.bind(py).clone();
            if parent.is_truthy()? {
                let mut filters = Vec::new();
                for edge in self.graph.adjacent(
                    py,
                    &parent,
                    Some(PyString::new(py, "feeds").as_any()),
                    false,
                )? {
                    let edge = edge.borrow(py);
                    let reference = attr_get(edge.attrs.bind(py), "role")?
                        .map(|role| role.eq("reference"))
                        .transpose()?
                        .unwrap_or(false);
                    if reference && let Some(source) = self.graph.node(py, edge.source.bind(py))? {
                        filters.push(self.item(&source.into_bound(py), None, &[])?);
                    }
                }
                kwargs.set_item("filtered_by", filters)?;
            }
        }
        reached.clear();
        self.classes.walk.bind(py).call((), Some(&kwargs))
    }

    // Terms

    fn term_definition(&self, node: &Bound<'py, Node>) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        let id = self.id_of(node)?;
        let this = node.borrow();
        let attrs = this.attrs.bind(py).clone();
        let get = |name: &str| -> PyResult<Bound<'py, PyAny>> {
            Ok(attr_get(&attrs, name)?.unwrap_or_else(|| self.none.clone()))
        };
        let empty = PyList::empty(py).into_any();
        let listed = |name: &str| -> PyResult<Bound<'py, PyList>> {
            to_list(&get_or(&attrs, name, &empty)?)
        };
        let traversal = self.traversal()?;
        let traversal = traversal.get();
        let mut columns: Vec<(String, Bound<'py, PyAny>)> = Vec::new();
        for (_, target) in self.ends(traversal, &id, EdgeKind::Defines, false) {
            let target = self.node_required(&target)?;
            columns.push((self.label_text(&target)?, self.item(&target, None, &[])?));
        }
        columns.sort_by(|a, b| a.0.cmp(&b.0));
        let mut narrower: Vec<(String, Bound<'py, PyAny>)> = Vec::new();
        for (edge, source) in self.ends(traversal, &id, EdgeKind::RelatesTo, true) {
            let edge = self.edge(traversal, edge)?;
            let role = attr_get(edge.borrow().attrs.bind(py), "role")?;
            if role.is_some_and(|role| role.eq("broader").unwrap_or(false)) {
                let name = self.node_required(&source)?.borrow().name.bind(py).clone();
                narrower.push((text_of(&name)?, name));
            }
        }
        narrower.sort_by(|a, b| a.0.cmp(&b.0));
        let (uses, built_from) = self.uses_of(traversal, &id)?;
        let status = get_or(&attrs, "status", &PyString::new(py, "draft").into_any())?.str()?;
        let metric = get("dbt_metric")?;
        let metric_type = if metric.is_truthy()? {
            metric.call_method1(pyo3::intern!(py, "get"), ("type",))?
        } else {
            self.none.clone()
        };
        let lacking = get("lacking_columns")?;
        let mut lacking_text = Vec::new();
        if lacking.is_truthy()? {
            for column in lacking.try_iter()? {
                lacking_text.push(column?.str()?);
            }
        }
        let kwargs = PyDict::new(py);
        kwargs.set_item("id", this.id.bind(py))?;
        kwargs.set_item("name", this.name.bind(py))?;
        kwargs.set_item("definition", this.description.bind(py))?;
        kwargs.set_item("status", status)?;
        kwargs.set_item("owner", get("owner")?)?;
        kwargs.set_item("approved", get("approved")?)?;
        kwargs.set_item("synonyms", listed("synonyms")?)?;
        kwargs.set_item("grain", get("grain")?)?;
        kwargs.set_item(
            "columns",
            columns.into_iter().map(|(_, c)| c).collect::<Vec<_>>(),
        )?;
        kwargs.set_item("filters", listed("filters")?)?;
        kwargs.set_item("unit", get("unit")?)?;
        kwargs.set_item("currency", get("currency")?)?;
        kwargs.set_item("related", listed("related")?)?;
        kwargs.set_item("broader", listed("broader")?)?;
        kwargs.set_item(
            "narrower",
            narrower.into_iter().map(|(_, n)| n).collect::<Vec<_>>(),
        )?;
        kwargs.set_item("uses", uses)?;
        kwargs.set_item("built_from", built_from)?;
        kwargs.set_item("exceptions", get("exceptions")?)?;
        kwargs.set_item("path", this.path.bind(py))?;
        kwargs.set_item("line", get("line")?)?;
        kwargs.set_item("iri", get("iri")?)?;
        kwargs.set_item("source", get("declared_in")?)?;
        kwargs.set_item("formula", get("formula")?)?;
        kwargs.set_item("metric_type", metric_type)?;
        kwargs.set_item("lacking", lacking_text)?;
        self.classes
            .term_definition
            .bind(py)
            .call((), Some(&kwargs))
    }

    /// The ids of the terms `id` uses: the ends of its `relates_to` edges with the role `uses`.
    fn used_ids(&self, traversal: &Traversal, id: &str) -> PyResult<Vec<String>> {
        let mut used = Vec::new();
        for (edge, target) in self.ends(traversal, id, EdgeKind::RelatesTo, false) {
            let edge = self.edge(traversal, edge)?;
            let role = attr_get(edge.borrow().attrs.bind(self.py), "role")?;
            if role.is_some_and(|role| role.eq("uses").unwrap_or(false)) {
                used.push(target);
            }
        }
        Ok(used)
    }

    /// The names of the terms `id` uses, and of those it is built from, directly or not (the
    /// latter empty where that is too much to work out): worked out here when asked, never
    /// stored, by the glossary's walk over the `uses` edges.
    fn uses_of(&self, traversal: &Traversal, id: &str) -> PyResult<(Names<'py>, Names<'py>)> {
        let direct = self.used_ids(traversal, id)?;
        if direct.is_empty() {
            return Ok((Vec::new(), Vec::new()));
        }
        let named = |ids: &[String]| -> PyResult<Vec<Bound<'py, PyAny>>> {
            let mut names: Vec<(String, Bound<'py, PyAny>)> = Vec::with_capacity(ids.len());
            for id in ids {
                let name = self.node_required(id)?.borrow().name.bind(self.py).clone();
                names.push((text_of(&name)?, name));
            }
            names.sort_by(|a, b| a.0.cmp(&b.0));
            Ok(names.into_iter().map(|(_, n)| n).collect())
        };
        let reached =
            crate::glossary::uses::reach_by(&id.to_owned(), |term| self.used_ids(traversal, term))?;
        let built_from = match reached {
            Some(ids) => named(&ids)?,
            None => Vec::new(),
        };
        Ok((named(&direct)?, built_from))
    }

    /// The terms in `terms`, approved first and retired last, each as its definition.
    fn term_definitions(
        &self,
        mut terms: Vec<Bound<'py, Node>>,
    ) -> PyResult<Vec<Bound<'py, PyAny>>> {
        let mut keyed = Vec::with_capacity(terms.len());
        for node in terms.drain(..) {
            let this = node.borrow();
            let status = get_or(this.attrs.bind(self.py), "status", &self.none)?;
            keyed.push((
                status_rank(&status)?,
                text_of(this.name.bind(self.py))?,
                node.clone(),
            ));
        }
        keyed.sort_by(|a, b| (a.0, &a.1).cmp(&(b.0, &b.1)));
        keyed
            .iter()
            .map(|(_, _, node)| self.term_definition(node))
            .collect()
    }
}

// The functions Python calls.

/// A graph's nodes, indexed for ranked search: what `graph.indexed('search', ...)` keeps.
#[pyclass(frozen, module = "konstruct._core")]
pub struct NodeSearch {
    nodes: Vec<Py<Node>>,
    core: Py<PySearchIndex>,
}

#[pymethods]
impl NodeSearch {
    #[new]
    fn new(graph: &Bound<'_, Graph>) -> PyResult<Self> {
        let py = graph.py();
        let this = graph.get();
        let mut index = crate::search::SearchIndex::default();
        let nodes = this.node_list(py)?;
        for node in &nodes {
            let bound = node.bind(py);
            let (id, kind, name, description, relation, is_term, standing) = {
                let n = bound.borrow();
                let kind = required(py, &n.kind, "a node's kind")?.into_owned();
                let standing = if kind == "term" {
                    Standing::Term
                } else if RELATION_KINDS.contains(&kind.as_str()) {
                    Standing::Relation
                } else if kind == "test" {
                    Standing::Test
                } else {
                    Standing::Other
                };
                let description = n.description.bind(py);
                let description = if description.is_truthy()? {
                    lower_text(description)?
                } else {
                    String::new()
                };
                let relation = n.relation.bind(py);
                let relation = if relation.is_truthy()? {
                    text_of(relation)?
                } else {
                    String::new()
                };
                (
                    required(py, &n.id, "a node's id")?.into_owned(),
                    kind.clone(),
                    lower_text(n.name.bind(py))?,
                    description,
                    relation,
                    kind == "term",
                    standing,
                )
            };
            let label = this.label_of(py, bound)?;
            let label_text = text_of(&label)?;
            let synonyms: Vec<String> = if is_term {
                match attr_get(bound.borrow().attrs.bind(py), "synonyms")? {
                    Some(found) => found
                        .try_iter()?
                        .map(|s| lower_text(&s?))
                        .collect::<PyResult<_>>()?,
                    None => Vec::new(),
                }
            } else {
                Vec::new()
            };
            let words = format!("{label_text} {relation} {}", synonyms.join(" "));
            let words = lower_text(&PyString::new(py, &words).into_any())?;
            index.add(Document {
                id: &id,
                kind: &kind,
                standing,
                name: &name,
                label: &lower_text(&label)?,
                names: &words,
                description: &description,
                synonyms: synonyms.iter().map(String::as_str).collect(),
            });
        }
        Ok(Self {
            nodes,
            core: Py::new(py, PySearchIndex { inner: index })?,
        })
    }

    /// The graph's nodes, in the order of the index's ordinals.
    #[getter]
    fn nodes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        list_of(py, self.nodes.iter().map(|n| n.clone_ref(py)))
    }

    /// The native index.
    #[getter]
    fn core(&self, py: Python<'_>) -> Py<PySearchIndex> {
        self.core.clone_ref(py)
    }
}

/// A graph's nodes by kind, in the graph's order, and its relations in that order too.
#[pyclass(frozen, module = "konstruct._core")]
pub struct NodeKinds {
    by_kind: std::collections::HashMap<String, Vec<Py<Node>>>,
    relations: Vec<Py<Node>>,
}

#[pymethods]
impl NodeKinds {
    #[new]
    fn new(graph: &Bound<'_, Graph>) -> PyResult<Self> {
        let py = graph.py();
        let mut by_kind: std::collections::HashMap<String, Vec<Py<Node>>> =
            std::collections::HashMap::new();
        let mut relations = Vec::new();
        for node in graph.get().node_list(py)? {
            let kind = text(py, &node.borrow(py).kind).map(std::borrow::Cow::into_owned);
            if let Some(kind) = kind {
                if RELATION_KINDS.contains(&kind.as_str()) {
                    relations.push(node.clone_ref(py));
                }
                by_kind.entry(kind).or_default().push(node);
            }
        }
        Ok(Self { by_kind, relations })
    }
}

/// `query.item`.
#[pyfunction]
#[pyo3(signature = (graph, node, step=None, **extra))]
pub(crate) fn item<'py>(
    graph: &Bound<'py, Graph>,
    node: &Bound<'py, Node>,
    step: Option<&Bound<'py, Step>>,
    extra: Option<&Bound<'py, PyDict>>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let mut fields = Vec::new();
    if let Some(extra) = extra {
        for (name, value) in extra.iter() {
            let name = name.cast_into::<PyString>()?;
            let at = FIELDS
                .iter()
                .position(|f| *f == name.to_str().unwrap_or(""))
                .ok_or_else(|| {
                    PyTypeError::new_err(format!(
                        "Item.__init__() got an unexpected keyword argument {}",
                        name.repr().map(|r| r.to_string()).unwrap_or_default()
                    ))
                })?;
            fields.push((at, value));
        }
    }
    match step {
        None => ask.item(node, None, &fields),
        Some(step) => {
            let step = step.borrow();
            let via = step.via.bind(ask.py);
            let via = if via.is_none() {
                None
            } else {
                Some(via.clone().cast_into::<Edge>()?)
            };
            ask.item(node, Some((step.depth.bind(ask.py), via.as_ref())), &fields)
        }
    }
}

/// `query.resolve_one`.
#[pyfunction]
pub(crate) fn resolve_one<'py>(
    graph: &Bound<'py, Graph>,
    reference: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, Node>> {
    Ask::new(graph)?.resolve_one(reference)
}

/// `query.suggest`.
#[pyfunction]
#[pyo3(signature = (graph, reference, limit=3))]
pub(crate) fn suggest<'py>(
    graph: &Bound<'py, Graph>,
    reference: &Bound<'py, PyString>,
    limit: i64,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    Ask::new(graph)?.suggest(reference, limit)
}

/// `query.impact` (`downstream`) and `query.trace`.
#[pyfunction]
#[pyo3(signature = (graph, reference, downstream, max_depth=None))]
pub(crate) fn walk<'py>(
    graph: &Bound<'py, Graph>,
    reference: &Bound<'py, PyString>,
    downstream: bool,
    max_depth: Option<i128>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let node = ask.resolve_one(reference)?;
    walk_node(&ask, &node, downstream, max_depth, true)
}

fn walk_node<'py>(
    ask: &Ask<'_, 'py>,
    node: &Bound<'py, Node>,
    downstream: bool,
    max_depth: Option<i128>,
    filtered: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let (traversal, visits) = ask.graph.walk_visits(ask.py, node, max_depth, downstream)?;
    let reached = ask.reaches(traversal.get(), visits)?;
    ask.walk(node, reached, downstream, filtered)
}

/// `query.path`.
#[pyfunction]
pub(crate) fn path<'py>(
    graph: &Bound<'py, Graph>,
    start: &Bound<'py, PyString>,
    end: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let py = ask.py;
    let start = ask.resolve_one(start)?;
    let end = ask.resolve_one(end)?;
    let traversal = ask.traversal()?;
    let index = traversal.get();
    let (from, to) = (ask.id_of(&start)?, ask.id_of(&end)?);
    let visits = match (index.core.node(&from), index.core.node(&to)) {
        (Some(from), Some(to)) => index.core.path(from, to),
        _ => Vec::new(),
    };
    let forward = PyString::new(py, "forward").into_any();
    let backward = PyString::new(py, "backward").into_any();
    let mut steps = Vec::new();
    for reach in ask.reaches(index, visits)? {
        let direction = match &reach.via {
            None => ask.none.clone(),
            Some(via) => {
                if via.borrow().source.bind(py).eq(&reach.previous)? {
                    forward.clone()
                } else {
                    backward.clone()
                }
            }
        };
        steps.push(ask.item(
            &reach.node,
            Some((&reach.depth, reach.via.as_ref())),
            &[(DIRECTION, direction)],
        )?);
    }
    let kwargs = PyDict::new(py);
    kwargs.set_item("start", ask.item(&start, None, &[])?)?;
    kwargs.set_item("end", ask.item(&end, None, &[])?)?;
    kwargs.set_item("steps", steps)?;
    ask.classes.path_result.bind(py).call((), Some(&kwargs))
}

/// `query.search_nodes`.
#[pyfunction]
#[pyo3(signature = (graph, text, limit=20, kinds=None))]
pub(crate) fn search_nodes<'py>(
    graph: &Bound<'py, Graph>,
    text: &Bound<'py, PyString>,
    limit: i64,
    kinds: Option<Vec<String>>,
) -> PyResult<Vec<Bound<'py, Node>>> {
    let ask = Ask::new(graph)?;
    Ok(ask
        .scored(text, limit, kinds.as_deref())?
        .into_iter()
        .map(|(node, _)| node)
        .collect())
}

/// `query.search` of words (`mode='keyword'`).
#[pyfunction]
#[pyo3(signature = (graph, text, limit=20, kinds=None))]
pub(crate) fn search<'py>(
    graph: &Bound<'py, Graph>,
    text: &Bound<'py, PyString>,
    limit: i64,
    kinds: Option<Vec<String>>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let py = ask.py;
    let mut results = Vec::new();
    for (node, score) in ask.scored(text, limit, kinds.as_deref())? {
        let rounded = PyFloat::new(py, score).call_method1(pyo3::intern!(py, "__round__"), (2,))?;
        results.push(ask.item(&node, None, &[(SCORE, rounded)])?);
    }
    ask.classes.search_result.bind(py).call1((text, results))
}

/// `query.list_nodes`.
#[pyfunction]
#[pyo3(signature = (graph, kinds=None))]
pub(crate) fn list_nodes<'py>(
    graph: &Bound<'py, Graph>,
    kinds: Option<Vec<String>>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let py = ask.py;
    let index = ask.kinds()?;
    let index = index.get();
    let chosen: Vec<String> = match kinds.filter(|kinds| !kinds.is_empty()) {
        Some(kinds) => kinds,
        None => {
            // Files are listed by default only in a graph that has them, so a listing of any
            // other is as it was before files were relations.
            let mut kinds: Vec<String> = RELATION_KINDS
                .iter()
                .filter(|kind| **kind != "file" || index.by_kind.contains_key("file"))
                .map(|kind| (*kind).to_owned())
                .collect();
            kinds.sort();
            kinds
        }
    };
    let mut listed: Vec<(usize, String, Bound<'py, Node>)> = Vec::new();
    let mut taken: HashSet<&str> = HashSet::new();
    for (at, kind) in chosen.iter().enumerate() {
        // A kind named twice is listed at its first place.
        if !taken.insert(kind.as_str()) {
            continue;
        }
        for node in index.by_kind.get(kind.as_str()).into_iter().flatten() {
            let node = node.bind(py).clone();
            listed.push((at, lower_text(&ask.label(&node)?)?, node));
        }
    }
    listed.sort_by(|a, b| (a.0, &a.1).cmp(&(b.0, &b.1)));
    let items = listed
        .iter()
        .map(|(_, _, node)| ask.item(node, None, &[]))
        .collect::<PyResult<Vec<_>>>()?;
    ask.classes.listing.bind(py).call1((chosen, items))
}

/// `query.define`.
#[pyfunction]
pub(crate) fn define<'py>(
    graph: &Bound<'py, Graph>,
    reference: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let py = ask.py;
    let words = reference.call_method0(pyo3::intern!(py, "split"))?;
    let needle =
        lower_text(&PyString::new(py, " ").call_method1(pyo3::intern!(py, "join"), (words,))?)?;
    let mut terms: Vec<Bound<'py, Node>> = Vec::new();
    for node in ask.kinds()?.get().by_kind.get("term").into_iter().flatten() {
        let node = node.bind(py).clone();
        let this = node.borrow();
        let mut hit = super::lower_is(this.name.bind(py), &needle)?
            || super::lower_is(this.id.bind(py), &needle)?;
        if !hit && let Some(synonyms) = attr_get(this.attrs.bind(py), "synonyms")? {
            for synonym in synonyms.try_iter()? {
                if super::lower_is(&synonym?, &needle)? {
                    hit = true;
                    break;
                }
            }
        }
        drop(this);
        if hit {
            terms.push(node);
        }
    }
    let mut column = ask.none.clone();
    if terms.is_empty() {
        let mut found = Vec::new();
        for node in ask.graph.resolve(py, reference)?.iter() {
            let node = node.cast_into::<Node>()?;
            if !kind_is(py, &node.borrow(), "term") {
                found.push(node);
            }
        }
        match found.len() {
            1 => {
                let target = &found[0];
                column = ask.item(target, None, &[])?;
                let traversal = ask.traversal()?;
                let traversal = traversal.get();
                for (edge, source) in
                    ask.ends(traversal, &ask.id_of(target)?, EdgeKind::Defines, true)
                {
                    let role =
                        attr_get(ask.edge(traversal, edge)?.borrow().attrs.bind(py), "role")?;
                    if !role.is_some_and(|role| role.eq("input").unwrap_or(false)) {
                        terms.push(ask.node_required(&source)?);
                    }
                }
            }
            0 => {
                let mut hints = Vec::new();
                for node in ask.scored(reference, 5, Some(&["term".to_owned()]))? {
                    hints.push(node.0.borrow().name.bind(py).clone());
                }
                if hints.is_empty() {
                    for (node, _) in ask.scored(reference, 5, None)? {
                        hints.push(ask.label(&node)?);
                    }
                }
                let suffix = if hints.is_empty() {
                    String::new()
                } else {
                    let names: Vec<String> = hints.iter().map(text_of).collect::<PyResult<_>>()?;
                    format!("; did you mean {}?", names.join(", "))
                };
                return Err(ask.query_error(
                    format!(
                        "no term or column matches {}{suffix}",
                        text_of(reference.repr()?.as_any())?
                    ),
                    Some(hints),
                    Some(format!("`konstruct search {needle}`")),
                ));
            }
            _ => {
                let mut ids = Vec::new();
                for node in found.iter().take(10) {
                    ids.push(ask.id_of(node)?);
                }
                return Err(ask.query_error(
                    format!(
                        "{} is ambiguous; use one of: {}",
                        text_of(reference.repr()?.as_any())?,
                        ids.join(", ")
                    ),
                    None,
                    None,
                ));
            }
        }
    }
    let definitions = ask.term_definitions(terms)?;
    let kwargs = PyDict::new(py);
    kwargs.set_item("query", reference)?;
    kwargs.set_item("terms", definitions)?;
    kwargs.set_item("column", column)?;
    ask.classes.definitions.bind(py).call((), Some(&kwargs))
}

/// `query.describe`.
#[pyfunction]
pub(crate) fn describe<'py>(
    graph: &Bound<'py, Graph>,
    reference: &Bound<'py, PyString>,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let py = ask.py;
    let node = ask.resolve_one(reference)?;
    let id = ask.id_of(&node)?;
    let kind = ask.kind_of(&node);
    let is_term = kind == "term";
    let kwargs = PyDict::new(py);
    kwargs.set_item("node", ask.item(&node, None, &[])?)?;
    let (attrs, none) = {
        let this = node.borrow();
        kwargs.set_item("relation", this.relation.bind(py))?;
        kwargs.set_item("parent", this.parent.bind(py))?;
        let origins = to_list(this.origins.bind(py))?;
        origins.sort()?;
        kwargs.set_item("origins", origins)?;
        (this.attrs.bind(py).clone(), ask.none.clone())
    };
    // A term's columns and related terms are listed below, with their resolved names.
    let described = PyDict::new(py);
    for pair in attrs.call_method0(pyo3::intern!(py, "items"))?.try_iter()? {
        let (name, value): (Bound<'py, PyAny>, Bound<'py, PyAny>) = pair?.extract()?;
        let skip = match name.cast::<PyString>() {
            Ok(name) => {
                let name = name.to_str()?;
                matches!(name, "expression" | "conditions" | "categories")
                    || (is_term && matches!(name, "columns" | "related" | "line"))
            }
            Err(_) => false,
        };
        if !skip {
            described.set_item(name, value)?;
        }
    }
    // The values a build profiled for a column are a field of their own, not an attribute.
    if let Some(categories) = attr_get(&attrs, "categories")?
        && categories.is_instance_of::<PyDict>()
    {
        kwargs.set_item("categories", categories)?;
    }
    let expression = attr_get(&attrs, "expression")?.unwrap_or_else(|| none.clone());
    let conditions = attr_get(&attrs, "conditions")?.unwrap_or_else(|| none.clone());
    if expression.is_truthy()? || conditions.is_truthy()? {
        let short_sql = py
            .import("konstruct.analysis.explain")?
            .getattr("short_sql")?;
        if expression.is_instance_of::<PyString>() {
            kwargs.set_item("expression", short_sql.call1((graph, &expression))?)?;
        }
        let only = PyDict::new(py);
        only.set_item("condition", true)?;
        let empty = PyList::empty(py).into_any();
        let mut shortened = Vec::new();
        for condition in get_or(&attrs, "conditions", &empty)?.try_iter()? {
            shortened.push(short_sql.call((graph, condition?), Some(&only))?);
        }
        kwargs.set_item("conditions", shortened)?;
    }
    // Tests are found on the columns of a node of any kind, as the columns are listed for a relation.
    let columns: Vec<Bound<'py, Node>> = {
        let id_object = node.borrow().id.clone_ref(py);
        ask.graph
            .columns(py, id_object.bind(py))?
            .into_iter()
            .map(|c| c.into_bound(py))
            .collect()
    };
    if RELATION_KINDS.contains(&kind.as_str()) {
        kwargs.set_item("columns", ask.items(&columns)?)?;
    }
    let traversal = ask.traversal()?;
    let traversal = traversal.get();
    let name_of = |id: &str| -> PyResult<(String, Bound<'py, PyAny>)> {
        let name = ask.node_required(id)?.borrow().name.bind(py).clone();
        Ok((text_of(&name)?, name))
    };
    let names = |ends: Vec<(u32, String)>| -> PyResult<Vec<(String, Bound<'py, PyAny>)>> {
        ends.iter().map(|(_, id)| name_of(id)).collect()
    };
    let sorted_unique = |mut found: Vec<(String, Bound<'py, PyAny>)>| -> Vec<Bound<'py, PyAny>> {
        found.sort_by(|a, b| a.0.cmp(&b.0));
        found.dedup_by(|a, b| a.0 == b.0);
        found.into_iter().map(|(_, name)| name).collect()
    };
    let mut checked = vec![id.clone()];
    for column in &columns {
        checked.push(ask.id_of(column)?);
    }
    let mut tests = Vec::new();
    for checked_id in &checked {
        tests.extend(names(ask.ends(
            traversal,
            checked_id,
            EdgeKind::Tests,
            true,
        ))?);
    }
    kwargs.set_item("tests", sorted_unique(tests))?;

    let core = &traversal.core;
    let neighbours_of = |flow: Flow| -> PyResult<BTreeSet<String>> {
        let mut found = BTreeSet::new();
        if let Some(ordinal) = core.node(&id).or_else(|| core.ordinal(&id)) {
            for (_, other) in core.neighbours(ordinal, flow) {
                let other = core.id(other);
                if ask.kind_of(&ask.node_required(other)?) != "dag" {
                    found.insert(other.to_owned());
                }
            }
        }
        Ok(found)
    };
    let upstream = neighbours_of(Flow::Upstream)?;
    let downstream = neighbours_of(Flow::Downstream)?;
    let mut defining = BTreeSet::new();
    for (edge, source) in ask.ends(traversal, &id, EdgeKind::Defines, true) {
        let role = attr_get(ask.edge(traversal, edge)?.borrow().attrs.bind(py), "role")?;
        if !role.is_some_and(|role| role.eq("input").unwrap_or(false)) {
            defining.insert(source);
        }
    }
    let neighbours = PyDict::new(py);
    for (name, ids, term) in [
        ("upstream", &upstream, false),
        ("downstream", &downstream, false),
        ("terms", &defining, true),
    ] {
        let mut ordered: Vec<(String, String, Bound<'py, Node>)> = Vec::new();
        for other in ids {
            let other = ask.node_required(other)?;
            let label = if term {
                let status = get_or(
                    other.borrow().attrs.bind(py),
                    "status",
                    &PyString::new(py, "draft").into_any(),
                )?;
                format!(
                    "{} ({})",
                    text_of(other.borrow().name.bind(py))?,
                    text_of(&status)?
                )
            } else {
                format!("{} ({})", ask.label_text(&other)?, ask.kind_of(&other))
            };
            ordered.push((label, ask.id_of(&other)?, other));
        }
        ordered.sort_by(|a, b| (&a.0, &a.1).cmp(&(&b.0, &b.1)));
        kwargs.set_item(
            name,
            ordered
                .iter()
                .map(|o| ask.python(&o.0))
                .collect::<PyResult<Vec<_>>>()?,
        )?;
        let nodes: Vec<Bound<'py, Node>> = ordered.into_iter().map(|o| o.2).collect();
        neighbours.set_item(name, ask.items(&nodes)?)?;
    }
    kwargs.set_item("neighbours", neighbours)?;

    let labels = |ends: Vec<(u32, String)>| -> PyResult<Vec<(String, Bound<'py, PyAny>)>> {
        ends.iter()
            .map(|(_, id)| {
                let label = ask.label(&ask.node_required(id)?)?;
                Ok((text_of(&label)?, label))
            })
            .collect()
    };
    if is_term {
        let mut defines = labels(ask.ends(traversal, &id, EdgeKind::Defines, false))?;
        defines.sort_by(|a, b| a.0.cmp(&b.0));
        kwargs.set_item(
            "defines",
            defines.into_iter().map(|(_, l)| l).collect::<Vec<_>>(),
        )?;
        let mut related = Vec::new();
        let mut narrower = Vec::new();
        for (arriving, ends) in [
            (false, ask.ends(traversal, &id, EdgeKind::RelatesTo, false)),
            (true, ask.ends(traversal, &id, EdgeKind::RelatesTo, true)),
        ] {
            for (edge, other) in ends {
                let role = attr_get(ask.edge(traversal, edge)?.borrow().attrs.bind(py), "role")?;
                if !role
                    .as_ref()
                    .map(Bound::is_truthy)
                    .transpose()?
                    .unwrap_or(false)
                {
                    related.push(name_of(&other)?);
                }
                if arriving && role.is_some_and(|role| role.eq("broader").unwrap_or(false)) {
                    narrower.push(name_of(&other)?);
                }
            }
        }
        kwargs.set_item("related", sorted_unique(related))?;
        let mut narrower = narrower;
        narrower.sort_by(|a, b| a.0.cmp(&b.0));
        if !narrower.is_empty() {
            described.set_item(
                "narrower",
                narrower.into_iter().map(|(_, n)| n).collect::<Vec<_>>(),
            )?;
        }
    }
    if kind == "dag" {
        kwargs.set_item(
            "tasks",
            names(ask.ends(traversal, &id, EdgeKind::Runs, false))?
                .into_iter()
                .map(|(_, n)| n)
                .collect::<Vec<_>>(),
        )?;
    }
    if kind == "task" {
        let mut runs = labels(ask.ends(traversal, &id, EdgeKind::Runs, false))?;
        runs.sort_by(|a, b| a.0.cmp(&b.0));
        kwargs.set_item("runs", runs.into_iter().map(|(_, l)| l).collect::<Vec<_>>())?;
        let after = names(ask.ends(traversal, &id, EdgeKind::Precedes, true))?;
        kwargs.set_item("after", after_sorted(after))?;
        let before = names(ask.ends(traversal, &id, EdgeKind::Precedes, false))?;
        kwargs.set_item("before", after_sorted(before))?;
    }
    kwargs.set_item("attrs", described)?;
    ask.classes.description.bind(py).call((), Some(&kwargs))
}

/// The names in `found`, in order, duplicates kept, as `sorted` of them is.
fn after_sorted<'py>(mut found: Vec<(String, Bound<'py, PyAny>)>) -> Vec<Bound<'py, PyAny>> {
    found.sort_by(|a, b| a.0.cmp(&b.0));
    found.into_iter().map(|(_, name)| name).collect()
}

/// `query.query`: the most relevant nodes for a question and their neighbourhood.
#[pyfunction]
#[pyo3(signature = (graph, question, limit=8, depth=1))]
pub(crate) fn query<'py>(
    graph: &Bound<'py, Graph>,
    question: &Bound<'py, PyString>,
    limit: i64,
    depth: i64,
) -> PyResult<Bound<'py, PyAny>> {
    let ask = Ask::new(graph)?;
    let py = ask.py;
    let lower = lower_text(question)?;
    let words: HashSet<&str> = tokens(&lower).into_iter().collect();
    let seeds = ask.scored(question, limit, None)?;
    let kwargs = PyDict::new(py);
    kwargs.set_item("question", question)?;
    if seeds.is_empty() {
        return ask.classes.query_result.bind(py).call((), Some(&kwargs));
    }
    let top_score = seeds[0].1;
    let chosen: Vec<Bound<'py, Node>> = seeds
        .iter()
        .filter(|(_, score)| *score >= top_score * 0.35)
        .map(|(node, _)| node.clone())
        .collect();
    let mut chosen_ids = BTreeSet::new();
    for node in &chosen {
        chosen_ids.insert(ask.id_of(node)?);
    }
    let mut seen: BTreeSet<String> = chosen_ids.clone();
    let traversal = ask.traversal()?;
    let traversal = traversal.get();
    let core = &traversal.core;
    let mut edge_seen: HashSet<u32> = HashSet::new();
    let mut edges = Vec::new();
    let item_class = ask.classes.edge_item.bind(py);
    for node in &chosen {
        let mut frontier = vec![ask.id_of(node)?];
        for _ in 0..depth.max(0) {
            // Nothing left to reach: the steps that remain of a depth that is not small add none.
            if frontier.is_empty() {
                break;
            }
            let mut following = Vec::new();
            for node_id in &frontier {
                let Some(ordinal) = core.ordinal(node_id) else {
                    continue;
                };
                let around: Vec<u32> = core
                    .outgoing(ordinal)
                    .iter()
                    .chain(core.incoming(ordinal))
                    .copied()
                    .collect();
                for edge_ordinal in around {
                    let ends = core.edge(edge_ordinal);
                    if ends.kind == EdgeKind::Contains || !edge_seen.insert(edge_ordinal) {
                        continue;
                    }
                    let edge = ask.edge(traversal, edge_ordinal)?;
                    let this = edge.borrow();
                    let (source, target) = (core.id(ends.source), core.id(ends.target));
                    let fields = PyDict::new(py);
                    fields.set_item("source", this.source.bind(py))?;
                    fields.set_item("target", this.target.bind(py))?;
                    fields.set_item("kind", this.kind.bind(py))?;
                    fields.set_item("source_label", ask.label(&ask.node_required(source)?)?)?;
                    fields.set_item("target_label", ask.label(&ask.node_required(target)?)?)?;
                    let attrs = this.attrs.bind(py);
                    fields.set_item(
                        "transform",
                        attr_get(attrs, "transform")?.unwrap_or_else(|| ask.none.clone()),
                    )?;
                    fields.set_item(
                        "role",
                        attr_get(attrs, "role")?.unwrap_or_else(|| ask.none.clone()),
                    )?;
                    edges.push(item_class.call((), Some(&fields))?);
                    for other in [source, target] {
                        if seen.insert(other.to_owned()) {
                            following.push(other.to_owned());
                        }
                    }
                }
            }
            frontier = following;
        }
    }
    kwargs.set_item("matches", ask.items(&chosen)?)?;
    kwargs.set_item("edges", edges)?;
    let mut neighbours = Vec::new();
    for id in seen
        .iter()
        .filter(|id| !chosen_ids.contains(*id))
        .take(NEIGHBOURS)
    {
        neighbours.push(ask.item(&ask.node_required(id)?, None, &[])?);
    }
    kwargs.set_item("neighbours", neighbours)?;

    // Definitions: terms that match nearly as well as the best match, and the terms that define
    // the best matching column or relation.
    let mut terms: Vec<Bound<'py, Node>> = Vec::new();
    let mut known: HashSet<String> = HashSet::new();
    for (node, score) in &seeds {
        if ask.kind_of(node) == "term"
            && *score >= top_score * 0.6
            && known.insert(ask.id_of(node)?)
        {
            terms.push(node.clone());
        }
    }
    let first = chosen.iter().find(|node| ask.kind_of(node) != "term");
    if let Some(first) = first {
        for (_, source) in ask.ends(traversal, &ask.id_of(first)?, EdgeKind::Defines, true) {
            if known.insert(source.clone()) {
                terms.push(ask.node_required(&source)?);
            }
        }
    }
    kwargs.set_item("definitions", ask.term_definitions(terms)?)?;

    // Impact or lineage follows the first matching column or relation, not a term.
    let top = first.unwrap_or(&chosen[0]);
    if DOWNSTREAM_WORDS.iter().any(|word| words.contains(word)) {
        kwargs.set_item("impact", walk_node(&ask, top, true, None, true)?)?;
    } else if UPSTREAM_WORDS.iter().any(|word| words.contains(word)) {
        kwargs.set_item("lineage", walk_node(&ask, top, false, None, true)?)?;
    }
    ask.classes.query_result.bind(py).call((), Some(&kwargs))
}

/// `query.term_definition`.
#[pyfunction]
pub(crate) fn term_definition<'py>(
    graph: &Bound<'py, Graph>,
    node: &Bound<'py, Node>,
) -> PyResult<Bound<'py, PyAny>> {
    Ask::new(graph)?.term_definition(node)
}

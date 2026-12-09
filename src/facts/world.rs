//! The world of a graph as facts to compare: its ontology's entities and relationships, each
//! entity's properties with the digest of their composed formulas, and every metric, proposals
//! included, with the conditions on its rows, its trust and its approvals.
//!
//! The ontology, the metrics and the composition of formulas and conditions are the questions
//! `konstruct.semantics` and `konstruct.analysis` answer; this asks them and holds what they say.

use std::collections::{BTreeMap, HashMap, HashSet};

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};

use super::formulas::Formulas;
use super::python::{bounded_text, condition_key};
use super::text::sha256_hex;
use crate::model::{Graph, Node};
use crate::python::{key, string};

/// `object.name`.
fn get<'py>(object: &Bound<'py, PyAny>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    object.getattr(name)
}

/// `list(object.name)`.
fn list<'py>(object: &Bound<'py, PyAny>, name: &str) -> PyResult<Bound<'py, PyList>> {
    items(&get(object, name)?)
}

/// `str(value)`, as the key of the text a Python string with lone surrogates keeps.
fn text_of(value: &Bound<'_, PyAny>) -> PyResult<String> {
    Ok(key(&value.str()?)?.into_owned())
}

/// The Python string that `text_of` pieces make once joined.
fn joined<'py>(py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyString>> {
    string(py, text)
}

/// `list(value)`.
fn items<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyList>> {
    PyList::new(value.py(), value.try_iter()?.collect::<PyResult<Vec<_>>>()?)
}

/// Evidence by its kind, without the file and line it was found in.
fn evidence<'py>(value: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyList>> {
    let found = super::python::world_evidence(value.py(), value)?;
    PyList::new(value.py(), found)
}

/// The status, owner and approval date of the business term called `name`.
fn approval<'py>(
    graph: &Graph,
    slug: &Bound<'py, PyAny>,
    target: &Bound<'py, PyDict>,
    name: &Bound<'py, PyAny>,
) -> PyResult<()> {
    let py = name.py();
    let term = if name.is_truthy()? {
        let id = format!("term.{}", text_of(&slug.call1((name,))?)?);
        graph.node(py, joined(py, &id)?.as_any())?
    } else {
        None
    };
    let none = || py.None().into_bound(py);
    let attrs = match &term {
        Some(term) => Some(
            term.bind(py)
                .borrow()
                .attrs
                .bind(py)
                .clone()
                .cast_into::<PyDict>()?,
        ),
        None => None,
    };
    let field = |name: &str| -> PyResult<Bound<'py, PyAny>> {
        Ok(match &attrs {
            Some(attrs) => attrs.get_item(name)?.unwrap_or_else(none),
            None => none(),
        })
    };
    target.set_item("status", field("status")?)?;
    let owner = field("owner")?;
    target.set_item(
        "owner",
        match owner.cast::<PyDict>() {
            Ok(owner) => owner.get_item("name")?.unwrap_or_else(none),
            Err(_) => none(),
        },
    )?;
    let approved = field("approved")?;
    target.set_item(
        "approved",
        if approved.is_truthy()? {
            approved.str()?.into_any()
        } else {
            none()
        },
    )?;
    Ok(())
}

/// The conditions on the rows `column` is computed over: those the pin composes for its relation
/// and every relation on its way, less the filters of its own relation that sit on no query it is
/// computed through (`shaped_by`), such as a CTE beside the one it reads. A join or a grouping is
/// kept whichever query it is in, as which rows it matches or merges can change any column of the
/// relation.
fn conditions_of<'py>(
    graph: &Graph,
    pinner: &Bound<'py, PyAny>,
    column: &Bound<'py, Node>,
) -> PyResult<BTreeMap<String, Bound<'py, PyString>>> {
    let py = column.py();
    let mut found = BTreeMap::new();
    let add = |texts: &Bound<'py, PyAny>, into: &mut BTreeMap<String, Bound<'py, PyString>>| {
        for text in texts.try_iter()? {
            let text = text?.cast_into::<PyString>()?;
            into.insert(key(&text)?.into_owned(), text);
        }
        PyResult::Ok(())
    };
    add(
        &pinner
            .call_method1("pin", (column,))?
            .getattr("conditions")?,
        &mut found,
    )?;
    let relation = graph.parent(py, &column.borrow())?;
    let positions = column
        .borrow()
        .attrs
        .bind(py)
        .cast::<PyDict>()?
        .get_item("shaped_by")?;
    let conditions = match &relation {
        Some(relation) => relation
            .bind(py)
            .borrow()
            .attrs
            .bind(py)
            .cast::<PyDict>()?
            .get_item("conditions")?,
        None => None,
    };
    let (Some(relation), Some(positions), Some(conditions)) = (relation, positions, conditions)
    else {
        return Ok(found);
    };
    let Ok(positions) = positions.cast_into::<PyList>() else {
        return Ok(found);
    };
    if !conditions.is_truthy()? {
        return Ok(found);
    }
    let (mut kept, mut dropped) = (BTreeMap::new(), BTreeMap::new());
    for (index, text) in conditions.try_iter()?.enumerate() {
        let text = text?.str()?;
        let owned = key(&text)?.into_owned();
        let head = owned
            .split_once(": ")
            .map_or(owned.as_str(), |(head, _)| head);
        let label = head.split_once(" BEFORE ").map_or(head, |(label, _)| label);
        let shaping =
            matches!(label, "WHERE" | "HAVING" | "QUALIFY") || label.ends_with(" JOIN WHERE");
        let composed = pinner
            .call_method1("condition", (relation.bind(py), &text))?
            .get_item(0)?;
        let listed = positions.contains(index)?;
        add(
            &composed,
            if shaping && !listed {
                &mut dropped
            } else {
                &mut kept
            },
        )?;
    }
    for name in dropped.keys() {
        if !kept.contains_key(name) {
            found.remove(name);
        }
    }
    Ok(found)
}

/// The world of `graph` as facts to compare, in the layout of `World.to_dict()` without its
/// notes (which the build of a world adds).
#[allow(clippy::too_many_lines)]
pub(super) fn world_of<'py>(
    graph: &Bound<'py, Graph>,
    ontology: Option<Bound<'py, PyAny>>,
    root: Option<Bound<'py, PyAny>>,
    previous: Option<Bound<'py, PyAny>>,
    formulas: Option<Bound<'py, Formulas>>,
    every: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let py = graph.py();
    let this = graph.get();
    let lock = py.import("konstruct.analysis.lock")?;
    let semantics = py.import("konstruct.semantics.world")?;
    let ontology = match ontology {
        Some(ontology) if ontology.is_truthy()? => ontology,
        _ => py
            .import("konstruct.semantics.ontology")?
            .getattr("derive")?
            .call1((graph,))?,
    };
    let meta = graph.getattr("meta")?.cast_into::<PyDict>()?;
    let root = match root {
        Some(root) if root.is_truthy()? => root,
        _ => {
            let held = meta.get_item("root")?;
            let held = match held {
                Some(held) if held.is_truthy()? => held.str()?.into_any(),
                _ => PyString::new(py, ".").into_any(),
            };
            py.import("pathlib")?.getattr("Path")?.call1((held,))?
        }
    };
    let pinner = lock.getattr("Pinner")?.call1((graph, root, py.None()))?;
    let formulas = match formulas {
        Some(formulas) => formulas,
        None => Bound::new(py, Formulas::made(graph, pinner.getattr("explainer")?)?)?,
    };
    let slug = py
        .import("konstruct.semantics.definitions")?
        .getattr("slug")?;
    let dialect = meta
        .get_item("dialect")?
        .filter(|d| d.is_instance_of::<PyString>());

    let entities = PyDict::new(py);
    let relationships = PyDict::new(py);
    let properties = PyDict::new(py);
    let metrics = PyDict::new(py);
    let digests = PyDict::new(py);
    let texts = PyDict::new(py);
    let conditions = PyDict::new(py);
    let previous_digests = match &previous {
        Some(previous) => Some(get(previous, "digests")?.cast_into::<PyDict>()?),
        None => None,
    };

    for item in get(&ontology, "entities")?.try_iter()? {
        let item = item?;
        let name = get(&item, "name")?;
        let facts = PyDict::new(py);
        facts.set_item("key", get(&item, "key")?)?;
        facts.set_item("keys", list(&item, "keys")?)?;
        facts.set_item("relations", list(&item, "relations")?)?;
        let term = get(&item, "term")?;
        facts.set_item("term", &term)?;
        approval(this, &slug, &facts, &term)?;
        facts.set_item("description", get(&item, "description")?)?;
        facts.set_item("confidence", get(&item, "confidence")?)?;
        facts.set_item("check", get(&item, "check")?)?;
        facts.set_item("evidence", evidence(&get(&item, "evidence")?)?)?;
        entities.set_item(&name, facts)?;
        // A property's type is left out: dbt's catalog, which gives most types, is today's.
        let mut by_label: HashMap<String, Bound<'py, Node>> = HashMap::new();
        let mut held: HashSet<String> = HashSet::new();
        for key_id in get(&item, "key_ids")?.try_iter()? {
            let Some(node) = this.node(py, &key_id?)? else {
                continue;
            };
            let parent = node.bind(py).borrow().parent.bind(py).clone();
            if parent.is_truthy()? && held.insert(key(parent.cast::<PyString>()?)?.into_owned()) {
                for column in graph.call_method1("columns_of", (&parent,))?.try_iter()? {
                    let column = column?.cast_into::<Node>()?;
                    let label = this.label_of(py, &column)?.cast_into::<PyString>()?;
                    by_label.insert(key(&label)?.into_owned(), column);
                }
            }
        }
        let found = semantics
            .getattr("properties")?
            .call1((graph, &ontology, &item))?;
        for prop in found.try_iter()? {
            let prop = prop?;
            let listed = PyList::empty(py);
            let columns = list(&prop, "columns")?;
            for label in columns.iter() {
                let Some(column) = by_label.get(&*key(label.cast::<PyString>()?)?) else {
                    continue;
                };
                let digest = formulas.get().digest(column)?;
                digests.set_item(&label, &digest)?;
                formulas
                    .get()
                    .labels(py)
                    .bind(py)
                    .set_item(&label, column)?;
                let entry = PyDict::new(py);
                entry.set_item("column", &label)?;
                entry.set_item("formula", &digest)?;
                listed.append(entry)?;
                let changed = match &previous_digests {
                    Some(before) => before
                        .get_item(&label)?
                        .is_none_or(|was| was.ne(&digest).unwrap_or(true)),
                    None => false,
                };
                if changed || (previous_digests.is_none() && every) {
                    formulas.get().word(column, &texts)?;
                }
            }
            let fact = PyDict::new(py);
            let prop_name = get(&prop, "name")?;
            fact.set_item("entity", &name)?;
            fact.set_item("name", &prop_name)?;
            fact.set_item("columns", &columns)?;
            fact.set_item("formulas", listed)?;
            fact.set_item("description", get(&prop, "description")?)?;
            fact.set_item("terms", list(&prop, "terms")?)?;
            fact.set_item("refers_to", get(&prop, "refers_to")?)?;
            let id = format!("{}.{}", text_of(&name)?, text_of(&prop_name)?);
            properties.set_item(joined(py, &id)?, fact)?;
        }
    }
    for relationship in get(&ontology, "relationships")?.try_iter()? {
        let relationship = relationship?;
        let id = joined(
            py,
            &format!(
                "{} -> {} ({})",
                text_of(&get(&relationship, "source")?)?,
                text_of(&get(&relationship, "target")?)?,
                text_of(&get(&relationship, "via")?)?
            ),
        )?;
        let fact = PyDict::new(py);
        for field in [
            "source",
            "target",
            "via",
            "cardinality",
            "tested",
            "confidence",
            "check",
        ] {
            fact.set_item(field, get(&relationship, field)?)?;
        }
        fact.set_item("evidence", evidence(&get(&relationship, "evidence")?)?)?;
        relationships.set_item(id, fact)?;
    }

    let found = semantics
        .getattr("all_metrics")?
        .call1((graph, &ontology))?;
    let by_name = PyDict::new(py);
    let mut rows_of: HashMap<String, Vec<Bound<'py, PyString>>> = HashMap::new();
    let mut rows = |column: &Bound<'py, Node>| -> PyResult<Vec<Bound<'py, PyString>>> {
        // A relation's columns share most of their conditions, and a world holds each once.
        let id = key(column.borrow().id.bind(py).cast::<PyString>()?)?.into_owned();
        if let Some(held) = rows_of.get(&id) {
            return Ok(held.clone());
        }
        let mut ids = Vec::new();
        for text in conditions_of(this, &pinner, column)?.into_values() {
            let text = bounded_text(&text)?;
            let id = PyString::new(py, &condition_key(&text)?);
            conditions.set_item(&id, &text)?;
            ids.push(id);
        }
        rows_of.insert(id, ids.clone());
        Ok(ids)
    };
    for metric in found.try_iter()? {
        let metric = metric?;
        let metric_columns = list(&metric, "columns")?;
        let mut held: Vec<Bound<'py, Node>> = Vec::new();
        for column in metric_columns.iter() {
            if let Some(node) = this.node(py, &get(&column, "id")?)? {
                held.push(node.into_bound(py));
            }
        }
        let fact = PyDict::new(py);
        let name = get(&metric, "name")?;
        fact.set_item("name", &name)?;
        for field in [
            "source",
            "proposed",
            "confidence",
            "definition",
            "status",
            "owner",
        ] {
            fact.set_item(field, get(&metric, field)?)?;
        }
        let approved = get(&metric, "approved")?;
        fact.set_item(
            "approved",
            if approved.is_truthy()? {
                approved.str()?.into_any()
            } else {
                py.None().into_bound(py)
            },
        )?;
        for field in ["entity", "grain", "unit", "currency"] {
            fact.set_item(field, get(&metric, field)?)?;
        }
        fact.set_item("filters", list(&metric, "filters")?)?;
        fact.set_item("formula", get(&metric, "formula")?)?;
        fact.set_item("aggregation", get(&metric, "aggregation")?)?;
        fact.set_item("additive", get(&metric, "additive")?)?;
        fact.set_item("synonyms", list(&metric, "synonyms")?)?;
        let mut names = Vec::new();
        let mut complete = true;
        for column in metric_columns.iter() {
            names.push(super::diff::Name::of(
                get(&column, "column")?.cast_into::<PyString>()?,
            )?);
            complete &= get(&column, "complete")?.is_truthy()?;
        }
        names.sort_by(|a, b| a.order.cmp(&b.order));
        fact.set_item(
            "columns",
            PyList::new(py, names.into_iter().map(|n| n.text))?,
        )?;
        let mut all = BTreeMap::new();
        for column in &held {
            for id in rows(column)? {
                let text = conditions.get_item(&id)?.expect("a condition just held");
                all.entry(key(text.cast::<PyString>()?)?.into_owned())
                    .or_insert(id);
            }
        }
        fact.set_item("rows", PyList::new(py, all.into_values())?)?;
        // A formula composed only so far (MAX_COMPOSED) reads alike past where it stops, so the
        // digest of its whole way to source says whether it changed there.
        let digest = if !complete && !held.is_empty() {
            let mut each = Vec::new();
            for column in &held {
                each.push(formulas.get().digest(column)?.extract::<String>()?);
            }
            each.sort();
            Some(sha256_hex(each.join("|").as_bytes()))
        } else {
            None
        };
        fact.set_item("digest", digest)?;
        // Each column's own formula and rows, so a number another model joins (a new model whose
        // column proposes the same number) is compared by the columns that held it before.
        if metric_columns.len() > 1 {
            let by_column = PyDict::new(py);
            for column in metric_columns.iter() {
                let Some(node) = this.node(py, &get(&column, "id")?)? else {
                    continue;
                };
                let each = PyDict::new(py);
                each.set_item("formula", get(&column, "formula")?)?;
                each.set_item("rows", rows(node.bind(py))?)?;
                by_column.set_item(get(&column, "column")?, each)?;
            }
            fact.set_item("by_column", by_column)?;
        } else {
            fact.set_item("by_column", py.None())?;
        }
        fact.set_item("evidence", evidence(&get(&metric, "evidence")?)?)?;
        match by_name.get_item(&name)? {
            Some(same) => same.cast_into::<PyList>()?.append(fact)?,
            None => by_name.set_item(&name, PyList::new(py, [fact])?)?,
        }
    }
    for (name, same) in by_name.iter() {
        let same = same.cast_into::<PyList>()?;
        let keys = super::python::unique_keys(py, name.cast::<PyString>()?, &same)?;
        for (key, fact) in keys.into_iter().zip(same.iter()) {
            metrics.set_item(key, fact)?;
        }
    }

    let result = PyDict::new(py);
    result.set_item("entities", entities)?;
    result.set_item("relationships", relationships)?;
    result.set_item("properties", properties)?;
    result.set_item("metrics", metrics)?;
    result.set_item("dialect", dialect)?;
    result.set_item("digests", digests)?;
    result.set_item("texts", texts)?;
    result.set_item("conditions", conditions)?;
    Ok(result)
}

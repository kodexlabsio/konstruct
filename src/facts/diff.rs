//! What changed from one world to another: the facts of each kind compared by name, something
//! gone and something new with the same signature taken as one thing renamed.

use std::collections::{HashMap, HashSet};

use pyo3::exceptions::{PyKeyError, PyTypeError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyMapping, PyString, PyTuple};

use super::text::words;
use crate::python::key;
use crate::write::encode::compact;

/// What a world holds, in the order changes are listed: the kind and the name of its dict.
const KINDS: [(&str, &str); 4] = [
    ("entity", "entities"),
    ("relationship", "relationships"),
    ("property", "properties"),
    ("metric", "metrics"),
];

/// Facts a world keeps to compare a metric by, which are not facts of their own.
const HELD: &str = "by_column";

/// A name in a world, with the key that orders it as Python orders text.
#[derive(Clone)]
pub(super) struct Name<'py> {
    pub(super) order: String,
    pub(super) text: Bound<'py, PyString>,
}

impl<'py> Name<'py> {
    pub(super) fn of(text: Bound<'py, PyString>) -> PyResult<Self> {
        Ok(Self {
            order: key(&text)?.into_owned(),
            text,
        })
    }
}

/// The dict `name` of `world`.
fn facts_of<'py>(world: &Bound<'py, PyAny>, name: &str) -> PyResult<Bound<'py, PyDict>> {
    Ok(world.getattr(name)?.cast_into::<PyDict>()?)
}

/// The names of `facts`, in order.
fn names<'py>(facts: &Bound<'py, PyDict>) -> PyResult<Vec<Name<'py>>> {
    let mut found = Vec::with_capacity(facts.len());
    for name in facts.keys() {
        found.push(Name::of(name.cast_into::<PyString>().map_err(|_| {
            PyTypeError::new_err("the names of facts are text")
        })?)?);
    }
    found.sort_by(|a, b| a.order.cmp(&b.order));
    Ok(found)
}

/// The facts of the item called `name`.
fn item<'py>(facts: &Bound<'py, PyDict>, name: &Name<'py>) -> PyResult<Bound<'py, PyDict>> {
    facts
        .get_item(&name.text)?
        .ok_or_else(|| PyKeyError::new_err(name.text.clone().unbind()))?
        .cast_into::<PyDict>()
        .map_err(Into::into)
}

/// The fact `name` of `facts`, or None.
fn fact<'py>(facts: &Bound<'py, PyDict>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    Ok(facts
        .get_item(name)?
        .unwrap_or_else(|| facts.py().None().into_bound(facts.py())))
}

/// A metric's `facts` with its `rows`, and each column's, as the conditions' texts, not their ids.
/// `facts` and `conditions` are mappings, a metric's `rows` any sequence.
pub(super) fn resolved<'py>(
    facts: &Bound<'py, PyAny>,
    conditions: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = facts.py();
    let get = |from: &Bound<'py, PyAny>, name: &str| from.call_method1("get", (name,));
    let rows = get(facts, "rows")?;
    if !rows.is_truthy()? {
        return Ok(facts.clone());
    }
    let mut any = false;
    for row in rows.try_iter()? {
        if conditions.contains(row?)? {
            any = true;
            break;
        }
    }
    if !any {
        return Ok(facts.clone());
    }
    let swap = |rows: &Bound<'py, PyAny>| -> PyResult<Bound<'py, PyList>> {
        let swapped = PyList::empty(py);
        for row in rows.try_iter()? {
            let row = row?;
            swapped.append(conditions.call_method1("get", (&row, &row))?)?;
        }
        Ok(swapped)
    };
    let found = PyDict::new(py);
    found.update(facts.cast::<PyMapping>()?)?;
    found.set_item("rows", swap(&rows)?)?;
    if let Ok(by_column) = get(facts, HELD)?.cast_into::<PyDict>() {
        let mapped = PyDict::new(py);
        for (label, each) in by_column.iter() {
            let own = PyDict::new(py);
            own.update(each.cast::<PyMapping>()?)?;
            let held = get(&each, "rows")?;
            let held = if held.is_truthy()? {
                held
            } else {
                PyList::empty(py).into_any()
            };
            own.set_item("rows", swap(&held)?)?;
            mapped.set_item(label, own)?;
        }
        found.set_item(HELD, mapped)?;
    }
    Ok(found.into_any())
}

/// What stays the same when something is renamed: an entity's keys; a metric's columns, formula
/// and definition together; a property's entity and composed formulas. None for what is never
/// taken as renamed (a relationship, or a property or metric with nothing to tell it by).
fn signature(kind: &str, facts: &Bound<'_, PyDict>) -> PyResult<Option<Vec<u8>>> {
    let py = facts.py();
    let found: Bound<'_, PyAny> = match kind {
        "entity" => {
            let keys = fact(facts, "keys")?;
            if !keys.is_truthy()? {
                return Ok(None);
            }
            keys
        }
        "metric"
            if fact(facts, "columns")?.is_truthy()? || fact(facts, "formula")?.is_truthy()? =>
        {
            PyList::new(
                py,
                [
                    fact(facts, "columns")?,
                    fact(facts, "formula")?,
                    fact(facts, "definition")?,
                ],
            )?
            .into_any()
        }
        "property" if fact(facts, "formulas")?.is_truthy()? => {
            let mut formulas = Vec::new();
            for each in fact(facts, "formulas")?.try_iter()? {
                let each = each?;
                formulas.push(Name::of(
                    each.get_item("formula")?
                        .cast_into::<PyString>()
                        .map_err(|_| PyTypeError::new_err("a formula's digest is text"))?,
                )?);
            }
            formulas.sort_by(|a, b| a.order.cmp(&b.order));
            formulas.dedup_by(|a, b| a.order == b.order);
            PyList::new(
                py,
                [
                    fact(facts, "entity")?,
                    PyList::new(py, formulas.into_iter().map(|n| n.text))?.into_any(),
                ],
            )?
            .into_any()
        }
        _ => return Ok(None),
    };
    Ok(Some(compact(&found, true)?))
}

/// Each fact that differs between `before` and `after`, with its value in each, but not the one
/// that names the item itself, which a rename changes, in the order of their names.
fn differences<'py>(
    kind: &str,
    before: &Bound<'py, PyDict>,
    after: &Bound<'py, PyDict>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = before.py();
    let own = matches!(kind, "metric" | "property").then_some("name");
    let none = py.None().into_bound(py);
    let mut differing: Vec<(Name<'py>, Bound<'py, PyAny>, Bound<'py, PyAny>)> = Vec::new();
    let mut consider =
        |name: Bound<'py, PyAny>, was: &Bound<'py, PyAny>, now: &Bound<'py, PyAny>| {
            let name = name
                .cast_into::<PyString>()
                .map_err(|_| PyTypeError::new_err("the names of facts are text"))?;
            let plain = name.to_str().ok();
            if plain.is_some_and(|text| own == Some(text) || text == HELD) || !was.ne(now)? {
                return PyResult::Ok(());
            }
            differing.push((Name::of(name)?, was.clone(), now.clone()));
            Ok(())
        };
    for (name, was) in before.iter() {
        let now = after.get_item(&name)?;
        consider(name, &was, now.as_ref().unwrap_or(&none))?;
    }
    for (name, now) in after.iter() {
        if !before.contains(&name)? {
            consider(name, &none, &now)?;
        }
    }
    differing.sort_by(|a, b| a.0.order.cmp(&b.0.order));
    let fields = PyDict::new(py);
    for (name, was, now) in differing {
        fields.set_item(&name.text, PyTuple::new(py, [was, now])?)?;
    }
    Ok(fields)
}

/// Proposed metrics renamed in their relation, perhaps changed besides, so their signatures
/// differ: where one proposal is gone from a relation and one is new in it that holds the same
/// columns (a grouping column renamed names each number of the relation anew: `fare by order
/// year` as `fare by revenue month`), or, one of each left, their names share a word, the new one
/// is the old one renamed (`net_revenue` as `net_revenue_settled`).
fn renamed_in_place<'py>(
    old: &Bound<'py, PyDict>,
    new: &Bound<'py, PyDict>,
    removed: &[Name<'py>],
    added: &[Name<'py>],
    renames: &HashMap<String, Name<'py>>,
) -> PyResult<Vec<(Name<'py>, Name<'py>)>> {
    type Pair<'py> = (Vec<Name<'py>>, Vec<Name<'py>>);
    let taken: HashSet<&str> = renames.values().map(|n| n.order.as_str()).collect();
    let mut by_relation: Vec<(String, Pair<'py>)> = Vec::new();
    let sides = [
        (
            0,
            removed
                .iter()
                .filter(|n| !taken.contains(n.order.as_str()))
                .collect::<Vec<_>>(),
            old,
        ),
        (
            1,
            added
                .iter()
                .filter(|n| !renames.contains_key(&n.order))
                .collect::<Vec<_>>(),
            new,
        ),
    ];
    for (side, listed, facts) in sides {
        for name in listed {
            let own = item(facts, name)?;
            if !fact(&own, "proposed")?.is_truthy()? {
                continue;
            }
            let mut relations = HashSet::new();
            let columns = fact(&own, "columns")?;
            if columns.is_truthy()? {
                for column in columns.try_iter()? {
                    let text = column?.str()?;
                    let text = key(&text)?;
                    relations.insert(
                        text.rsplit_once('.')
                            .map_or("", |(head, _)| head)
                            .to_owned(),
                    );
                }
            }
            if relations.len() == 1 {
                let relation = relations.into_iter().next().expect("one relation");
                let at = match by_relation.iter().position(|(r, _)| *r == relation) {
                    Some(at) => at,
                    None => {
                        by_relation.push((relation, (Vec::new(), Vec::new())));
                        by_relation.len() - 1
                    }
                };
                let pair = &mut by_relation[at].1;
                if side == 0 { &mut pair.0 } else { &mut pair.1 }.push(name.clone());
            }
        }
    }
    let mut found = Vec::new();
    for (_, (gone, came)) in by_relation {
        let mut held: Vec<(Vec<u8>, Pair<'py>)> = Vec::new();
        for (side, listed, facts) in [(0, &gone, old), (1, &came, new)] {
            for name in listed {
                let own = item(facts, name)?;
                let columns = fact(&own, "columns")?;
                let mut texts = Vec::new();
                if columns.is_truthy()? {
                    for column in columns.try_iter()? {
                        let text = column?.str()?;
                        texts.push(Name::of(text)?);
                    }
                }
                texts.sort_by(|a, b| a.order.cmp(&b.order));
                let listed = PyList::new(own.py(), texts.into_iter().map(|n| n.text))?;
                let columns = compact(listed.as_any(), false)?;
                let at = match held.iter().position(|(c, _)| *c == columns) {
                    Some(at) => at,
                    None => {
                        held.push((columns, (Vec::new(), Vec::new())));
                        held.len() - 1
                    }
                };
                let pair = &mut held[at].1;
                if side == 0 { &mut pair.0 } else { &mut pair.1 }.push(name.clone());
            }
        }
        let mut paired: Vec<(Name<'py>, Name<'py>)> = Vec::new();
        for (_, (g, c)) in &held {
            if let ([g], [c]) = (g.as_slice(), c.as_slice()) {
                paired.push((c.clone(), g.clone()));
            }
        }
        found.extend(paired.iter().cloned());
        let gone: Vec<_> = gone
            .into_iter()
            .filter(|n| !paired.iter().any(|(_, g)| g.order == n.order))
            .collect();
        let came: Vec<_> = came
            .into_iter()
            .filter(|n| !paired.iter().any(|(c, _)| c.order == n.order))
            .collect();
        if let ([gone], [came]) = (gone.as_slice(), came.as_slice()) {
            let (a, b) = (words(&gone.order), words(&came.order));
            if a.intersection(&b).next().is_some() {
                found.push((came.clone(), gone.clone()));
            }
        }
    }
    Ok(found)
}

/// What changed from the world `a` to the world `b`, by kind and then by name, as rows of
/// `(kind, name, status, before, after, fields, renamed_from)`.
#[allow(clippy::type_complexity)]
pub(super) fn world_diff<'py>(
    a: &Bound<'py, PyAny>,
    b: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyTuple>>> {
    let py = a.py();
    let mut changes = Vec::new();
    for (kind, plural) in KINDS {
        let (mut old, mut new) = (facts_of(a, plural)?, facts_of(b, plural)?);
        if kind == "metric" {
            // Compared by the texts of their conditions, which equal ids stand for alike.
            for (facts, world) in [(&mut old, a), (&mut new, b)] {
                let conditions = facts_of(world, "conditions")?;
                let swapped = PyDict::new(py);
                for (name, each) in facts.iter() {
                    swapped.set_item(name, resolved(&each, conditions.as_any())?)?;
                }
                *facts = swapped;
            }
        }
        let (old_names, new_names) = (names(&old)?, names(&new)?);
        let in_new: HashSet<&str> = new_names.iter().map(|n| n.order.as_str()).collect();
        let in_old: HashSet<&str> = old_names.iter().map(|n| n.order.as_str()).collect();
        let removed: Vec<Name> = old_names
            .iter()
            .filter(|n| !in_new.contains(n.order.as_str()))
            .cloned()
            .collect();
        let added: Vec<Name> = new_names
            .iter()
            .filter(|n| !in_old.contains(n.order.as_str()))
            .cloned()
            .collect();
        // What is gone and what is new, by what stays the same: one of each is one thing renamed.
        let mut by_signature: Vec<(Vec<u8>, (Vec<Name>, Vec<Name>))> = Vec::new();
        let mut index: HashMap<Vec<u8>, usize> = HashMap::new();
        for (side, listed, facts) in [(0, &removed, &old), (1, &added, &new)] {
            for name in listed {
                let Some(found) = signature(kind, &item(facts, name)?)? else {
                    continue;
                };
                let at = *index.entry(found.clone()).or_insert_with(|| {
                    by_signature.push((found, (Vec::new(), Vec::new())));
                    by_signature.len() - 1
                });
                let pair = &mut by_signature[at].1;
                if side == 0 { &mut pair.0 } else { &mut pair.1 }.push(name.clone());
            }
        }
        let mut renames: HashMap<String, Name> = HashMap::new();
        for (_, (gone, came)) in &by_signature {
            if let ([gone], [came]) = (gone.as_slice(), came.as_slice()) {
                renames.insert(came.order.clone(), gone.clone());
            }
        }
        if kind == "metric" {
            for (came, gone) in renamed_in_place(&old, &new, &removed, &added, &renames)? {
                renames.insert(came.order, gone);
            }
        }
        let mut found: Vec<(String, Bound<'py, PyTuple>)> = Vec::new();
        for name in old_names
            .iter()
            .filter(|n| in_new.contains(n.order.as_str()))
        {
            let (before, after) = (item(&old, name)?, item(&new, name)?);
            let fields = differences(kind, &before, &after)?;
            if !fields.is_empty() {
                found.push((
                    name.order.clone(),
                    PyTuple::new(
                        py,
                        [
                            kind.into_pyobject(py)?.into_any(),
                            name.text.clone().into_any(),
                            "changed".into_pyobject(py)?.into_any(),
                            before.into_any(),
                            after.into_any(),
                            fields.into_any(),
                            py.None().into_bound(py),
                        ],
                    )?,
                ));
            }
        }
        for name in &added {
            let after = item(&new, name)?;
            let row = match renames.get(&name.order) {
                Some(was) => {
                    let before = item(&old, was)?;
                    let fields = differences(kind, &before, &after)?;
                    [
                        kind.into_pyobject(py)?.into_any(),
                        name.text.clone().into_any(),
                        "renamed".into_pyobject(py)?.into_any(),
                        before.into_any(),
                        after.into_any(),
                        fields.into_any(),
                        was.text.clone().into_any(),
                    ]
                }
                None => [
                    kind.into_pyobject(py)?.into_any(),
                    name.text.clone().into_any(),
                    "added".into_pyobject(py)?.into_any(),
                    py.None().into_bound(py),
                    after.into_any(),
                    PyDict::new(py).into_any(),
                    py.None().into_bound(py),
                ],
            };
            found.push((name.order.clone(), PyTuple::new(py, row)?));
        }
        let taken: HashSet<&str> = renames.values().map(|n| n.order.as_str()).collect();
        for name in removed.iter().filter(|n| !taken.contains(n.order.as_str())) {
            found.push((
                name.order.clone(),
                PyTuple::new(
                    py,
                    [
                        kind.into_pyobject(py)?.into_any(),
                        name.text.clone().into_any(),
                        "removed".into_pyobject(py)?.into_any(),
                        item(&old, name)?.into_any(),
                        py.None().into_bound(py),
                        PyDict::new(py).into_any(),
                        py.None().into_bound(py),
                    ],
                )?,
            ));
        }
        found.sort_by(|a, b| a.0.cmp(&b.0));
        changes.extend(found.into_iter().map(|(_, row)| row));
    }
    Ok(changes)
}

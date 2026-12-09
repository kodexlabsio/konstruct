//! `konstruct._core.brief_plan`.

use pyo3::prelude::*;

/// The terms to show for a question: `(asked, named, shown, built_from_hidden)`. `names` holds each
/// term's name and synonyms, `deps` what each term is built from, `found` the terms search found
/// by meaning, `hidden` the terms to hide, all by term number, and the question and names in
/// lower case.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
#[pyo3(signature = (question, names, deps, found, hidden, asked, shown))]
pub(crate) fn brief_plan(
    py: Python<'_>,
    question: &str,
    names: Vec<Vec<String>>,
    deps: Vec<Vec<u32>>,
    found: Vec<u32>,
    hidden: Vec<u32>,
    asked: usize,
    shown: usize,
) -> (Vec<u32>, Vec<u32>, Vec<u32>, Vec<bool>) {
    py.detach(|| {
        let names: Vec<Vec<&str>> = names
            .iter()
            .map(|n| n.iter().map(String::as_str).collect())
            .collect();
        let plan = super::plan(question, &names, &deps, &found, &hidden, asked, shown);
        (plan.asked, plan.named, plan.shown, plan.built_from_hidden)
    })
}

/// The term `name` (in lower case) is the name of, by term number: its name or synonym, what a
/// parenthesised group of one gives, or its initials; None when no term has the name.
#[pyfunction]
pub(crate) fn brief_find(py: Python<'_>, name: &str, names: Vec<Vec<String>>) -> Option<u32> {
    py.detach(|| {
        let names: Vec<Vec<&str>> = names
            .iter()
            .map(|n| n.iter().map(String::as_str).collect())
            .collect();
        super::find(name, &names)
    })
}

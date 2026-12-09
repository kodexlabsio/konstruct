//! `konstruct._core.shortest_key_path`.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// The fewest links from any of `starts` to any of `ends`, as `(link index, walked from the
/// first relation of the link)`; None when no chain joins them. `links` are `(from, to)` pairs of
/// relation numbers, which are dense: a number that cannot belong to one of the relations named
/// (more than there are numbers given) is a `ValueError`, not an allocation of its size.
#[pyfunction]
pub(crate) fn shortest_key_path(
    py: Python<'_>,
    links: Vec<(u32, u32)>,
    starts: Vec<u32>,
    ends: Vec<u32>,
) -> PyResult<Option<Vec<(u32, bool)>>> {
    let named = links.len() * 2 + starts.len() + ends.len();
    let numbers = links
        .iter()
        .flat_map(|&(a, b)| [a, b])
        .chain(starts.iter().copied())
        .chain(ends.iter().copied());
    for number in numbers {
        if number as usize >= named {
            return Err(PyValueError::new_err(format!(
                "relation number {number} is out of range: {named} numbers were given"
            )));
        }
    }
    Ok(py.detach(|| super::shortest(&links, &starts, &ends)))
}

//! Python values as compact JSON, as `konstruct.core.jsonio.dumps` writes them with orjson and
//! `default=str`: no spaces, non-ASCII kept, a value JSON has no form for written as its `str`.
//! Facts hold text, numbers, booleans, None, lists and dicts, which is all this writes itself.

use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::write::{float, signed, string, unsigned};

/// The deepest nesting written, as orjson allowed it.
const MAX_DEPTH: usize = 254;

/// The text of `text` to write: UTF-8, or a `TypeError` for a lone surrogate, as orjson refused it.
pub(super) fn utf8<'a>(text: &'a Bound<'_, PyString>) -> PyResult<&'a str> {
    text.to_str()
        .map_err(|_| PyTypeError::new_err("str is not valid UTF-8: surrogates not allowed"))
}

/// `value` as compact JSON text appended to `out`; with `sorted`, each dict's keys in order.
pub(super) fn write(
    out: &mut Vec<u8>,
    value: &Bound<'_, PyAny>,
    sorted: bool,
    depth: usize,
) -> PyResult<()> {
    if value.is_none() {
        out.extend_from_slice(b"null");
    } else if let Ok(text) = value.cast::<PyString>() {
        string(out, utf8(text)?.as_bytes());
    } else if let Ok(flag) = value.cast::<PyBool>() {
        out.extend_from_slice(if flag.is_true() { b"true" } else { b"false" });
    } else if value.is_instance_of::<PyInt>() {
        if let Ok(n) = value.extract::<i64>() {
            signed(out, n);
        } else if let Ok(n) = value.extract::<u64>() {
            unsigned(out, n);
        } else {
            return Err(PyTypeError::new_err("Integer exceeds 64-bit range"));
        }
    } else if let Ok(number) = value.cast::<PyFloat>() {
        float(out, number.value());
    } else if let Ok(list) = value.cast::<PyList>() {
        sequence(out, list.iter(), sorted, depth)?;
    } else if let Ok(tuple) = value.cast::<PyTuple>() {
        sequence(out, tuple.iter(), sorted, depth)?;
    } else if let Ok(dict) = value.cast::<PyDict>() {
        mapping(out, dict, sorted, depth)?;
    } else {
        // `default=str`.
        string(out, utf8(&value.str()?)?.as_bytes());
    }
    Ok(())
}

fn sequence<'py>(
    out: &mut Vec<u8>,
    items: impl Iterator<Item = Bound<'py, PyAny>>,
    sorted: bool,
    depth: usize,
) -> PyResult<()> {
    if depth >= MAX_DEPTH {
        return Err(PyTypeError::new_err("Recursion limit reached"));
    }
    out.push(b'[');
    for (at, item) in items.enumerate() {
        if at > 0 {
            out.push(b',');
        }
        write(out, &item, sorted, depth + 1)?;
    }
    out.push(b']');
    Ok(())
}

fn mapping(
    out: &mut Vec<u8>,
    dict: &Bound<'_, PyDict>,
    sorted: bool,
    depth: usize,
) -> PyResult<()> {
    if depth >= MAX_DEPTH {
        return Err(PyTypeError::new_err("Recursion limit reached"));
    }
    let mut items = Vec::with_capacity(dict.len());
    for (key, value) in dict.iter() {
        let text = if let Ok(text) = key.cast::<PyString>() {
            utf8(text)?.to_owned()
        } else if key.is_instance_of::<PyInt>() && !key.is_instance_of::<PyBool>() {
            key.str()?.to_str()?.to_owned()
        } else {
            return Err(PyTypeError::new_err("Dict key must be str"));
        };
        items.push((text, value));
    }
    if sorted {
        items.sort_by(|a, b| a.0.cmp(&b.0));
    }
    out.push(b'{');
    for (at, (key, value)) in items.iter().enumerate() {
        if at > 0 {
            out.push(b',');
        }
        string(out, key.as_bytes());
        out.push(b':');
        write(out, value, sorted, depth + 1)?;
    }
    out.push(b'}');
    Ok(())
}

/// `value` as compact JSON text.
pub(super) fn dumps(value: &Bound<'_, PyAny>, sorted: bool) -> PyResult<Vec<u8>> {
    let mut out = Vec::with_capacity(128);
    write(&mut out, value, sorted, 0)?;
    Ok(out)
}

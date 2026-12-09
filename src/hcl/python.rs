//! `konstruct._core.hcl_parse` and the records it returns, `Block` and `Ref`, which
//! `konstruct.inputs.hcl` names. The values are Python's: a dict, a list, a str, an int, a float,
//! a bool or None, and a `Ref` for an expression kept as text. A text that is not read raises
//! `HclFailure`, whose arguments are the problem and its line, for `konstruct.inputs.hcl` to raise
//! as `HclError`; one nested too deeply raises `RecursionError` and one too large `MemoryError`,
//! which a reader of files reports as a problem with that file.
//!
//! The records are dataclasses to everything that asks (`dataclasses.fields`, `is_dataclass`,
//! `__match_args__`), as the Python reader's were.
//!
//! A Python `str` can hold a lone surrogate, which Rust text cannot. Such a text is read with each
//! surrogate standing as a character of a private-use run that the text does not use, and every
//! string handed back is turned back into the surrogate, so a surrogate is read as the character
//! it is: kept in a string, refused outside one.

use std::borrow::Cow;

use pyo3::exceptions::{PyException, PyMemoryError, PyRecursionError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyInt, PyList, PyModule, PyString, PyTuple, PyType};

use super::{Block as Parsed, Failure, MAX_BYTES, MAX_DEPTH, Value};
use crate::model::{install_dataclass, spec};
use crate::pysyntax::python::{
    deep_copy, dict_or_new, list_or_new, reduce, repr_of, same_fields, shallow_copy,
};

pyo3::create_exception!(
    _core,
    HclFailure,
    PyException,
    "A text that is not HCL this reader understands. The arguments are the problem and its line."
);

/// An expression Terraform evaluates, kept as its text.
#[pyclass(module = "konstruct.inputs.hcl", frozen)]
pub struct Ref {
    #[pyo3(get)]
    text: Py<PyString>,
}

const REF_FIELDS: [&str; 1] = ["text"];

#[pymethods]
impl Ref {
    #[new]
    fn new(text: Bound<'_, PyString>) -> Self {
        Ref {
            text: text.unbind(),
        }
    }

    fn __eq__(slf: &Bound<'_, Self>, other: &Bound<'_, PyAny>) -> PyResult<bool> {
        same_fields(slf.as_any(), other, &REF_FIELDS)
    }

    /// What a frozen dataclass hashes: the tuple of its fields.
    fn __hash__(&self, py: Python<'_>) -> PyResult<isize> {
        PyTuple::new(py, [self.text.bind(py)])?.hash()
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf.as_any(), "Ref", &REF_FIELDS)
    }

    fn __reduce__<'py>(
        slf: &Bound<'py, Self>,
    ) -> PyResult<(Bound<'py, PyType>, Bound<'py, PyTuple>)> {
        reduce(slf.as_any(), &REF_FIELDS)
    }
}

/// A block such as `resource "fivetran_connector" "pg" { ... }`.
#[pyclass(module = "konstruct.inputs.hcl")]
pub struct Block {
    #[pyo3(get, set, name = "type")]
    kind: Py<PyString>,
    #[pyo3(get, set)]
    labels: Py<PyList>,
    #[pyo3(get, set)]
    line: usize,
    /// Its arguments written as attributes (`service = "postgres"`).
    #[pyo3(get, set)]
    arguments: Py<PyDict>,
    #[pyo3(get, set)]
    blocks: Py<PyList>,
}

const BLOCK_FIELDS: [&str; 5] = ["type", "labels", "line", "arguments", "blocks"];

#[pymethods]
impl Block {
    /// `labels` is any sequence of strings, kept as the list it is made into.
    #[new]
    #[pyo3(signature = (r#type, labels, line, arguments=None, blocks=None))]
    fn new(
        py: Python<'_>,
        r#type: Bound<'_, PyString>,
        labels: &Bound<'_, PyAny>,
        line: usize,
        arguments: Option<Bound<'_, PyDict>>,
        blocks: Option<Bound<'_, PyList>>,
    ) -> PyResult<Self> {
        let labels = match labels.cast::<PyList>() {
            Ok(list) => list.clone(),
            Err(_) => py
                .get_type::<PyList>()
                .call1((labels,))?
                .cast_into::<PyList>()?,
        };
        Ok(Block {
            kind: r#type.unbind(),
            labels: labels.unbind(),
            line,
            arguments: dict_or_new(py, arguments).unbind(),
            blocks: list_or_new(py, blocks).unbind(),
        })
    }

    /// The first nested block of a type.
    #[pyo3(name = "block")]
    fn first(&self, py: Python<'_>, r#type: &Bound<'_, PyAny>) -> PyResult<Option<Py<Block>>> {
        for item in self.blocks.bind(py).iter() {
            if let Ok(found) = item.cast::<Block>()
                && found.borrow().kind.bind(py).as_any().eq(r#type)?
            {
                return Ok(Some(found.clone().unbind()));
            }
        }
        Ok(None)
    }

    fn __eq__(slf: &Bound<'_, Self>, other: &Bound<'_, PyAny>) -> PyResult<bool> {
        same_fields(slf.as_any(), other, &BLOCK_FIELDS)
    }

    fn __repr__(slf: &Bound<'_, Self>) -> PyResult<String> {
        repr_of(slf.as_any(), "Block", &BLOCK_FIELDS)
    }

    fn __copy__<'py>(slf: &Bound<'py, Self>) -> PyResult<Bound<'py, PyAny>> {
        shallow_copy(slf.as_any(), &BLOCK_FIELDS)
    }

    fn __deepcopy__<'py>(
        slf: &Bound<'py, Self>,
        memo: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        deep_copy(slf.as_any(), &BLOCK_FIELDS, memo)
    }

    fn __reduce__<'py>(
        slf: &Bound<'py, Self>,
    ) -> PyResult<(Bound<'py, PyType>, Bound<'py, PyTuple>)> {
        reduce(slf.as_any(), &BLOCK_FIELDS)
    }
}

/// How many characters of the private-use run stand for the surrogates, U+D800 to U+DFFF.
const SURROGATES: u32 = 0x800;
const FIRST_SURROGATE: u32 = 0xD800;

/// How the strings that are handed back are made: as they are, or with the characters that stand
/// for lone surrogates (a run of [`SURROGATES`] from `base`) turned back into them.
#[derive(Clone, Copy)]
struct Out {
    base: Option<u32>,
}

impl Out {
    fn string<'py>(self, py: Python<'py>, text: &str) -> PyResult<Bound<'py, PyString>> {
        let Some(base) = self.base else {
            return Ok(PyString::new(py, text));
        };
        let stands = |c: char| (base..base + SURROGATES).contains(&(c as u32));
        if !text.chars().any(stands) {
            return Ok(PyString::new(py, text));
        }
        let mut units = Vec::with_capacity(text.len() * 4);
        for c in text.chars() {
            let unit = if stands(c) {
                FIRST_SURROGATE + (c as u32 - base)
            } else {
                c as u32
            };
            units.extend_from_slice(&unit.to_le_bytes());
        }
        Ok(PyBytes::new(py, &units)
            .call_method1("decode", ("utf-32-le", "surrogatepass"))?
            .cast_into::<PyString>()?)
    }
}

/// The text of `source` for the reader, and how to hand its strings back.
fn text_of<'a>(source: &'a Bound<'_, PyString>) -> PyResult<(Cow<'a, str>, Out)> {
    if let Ok(text) = source.to_str() {
        return Ok((Cow::Borrowed(text), Out { base: None }));
    }
    let encoded = source.call_method1("encode", ("utf-32-le", "surrogatepass"))?;
    let points: Vec<u32> = encoded
        .cast::<PyBytes>()?
        .as_bytes()
        .as_chunks::<4>()
        .0
        .iter()
        .map(|chunk| u32::from_le_bytes(*chunk))
        .collect();
    // The first run of the private-use planes that the text does not use.
    let mut used: Vec<u32> = points
        .iter()
        .copied()
        .filter(|p| (0xF0000..=0x10FFFF).contains(p))
        .collect();
    used.sort_unstable();
    let mut base = 0xF0000;
    for point in used {
        if point >= base + SURROGATES {
            break;
        }
        base = base.max(point + 1);
    }
    if base + SURROGATES > 0x10FFFE {
        return Err(PyValueError::new_err(
            "the text uses too many private-use characters to hold its surrogates",
        ));
    }
    let mapped = points
        .iter()
        .map(|&p| {
            if (FIRST_SURROGATE..FIRST_SURROGATE + SURROGATES).contains(&p) {
                char::from_u32(base + (p - FIRST_SURROGATE))
            } else {
                char::from_u32(p)
            }
        })
        .collect::<Option<String>>()
        .ok_or_else(|| PyValueError::new_err("the text is not Unicode"))?;
    Ok((Cow::Owned(mapped), Out { base: Some(base) }))
}

fn pair_dict<'py>(
    py: Python<'py>,
    out: Out,
    pairs: &[(Cow<'_, str>, Value<'_>)],
) -> PyResult<Bound<'py, PyDict>> {
    let dict = PyDict::new(py);
    for (key, value) in pairs {
        dict.set_item(out.string(py, key)?, python_value(py, out, value)?)?;
    }
    Ok(dict)
}

fn python_value<'py>(py: Python<'py>, out: Out, value: &Value<'_>) -> PyResult<Bound<'py, PyAny>> {
    Ok(match value {
        Value::Null => py.None().into_bound(py),
        Value::Bool(b) => pyo3::types::PyBool::new(py, *b).to_owned().into_any(),
        Value::Int(n) => PyInt::new(py, *n).into_any(),
        // Python's own conversion, so a number past its digit limit is refused as it always was.
        Value::BigInt(text) => py.get_type::<PyInt>().call1((text,))?,
        Value::Float(f) => PyFloat::new(py, *f).into_any(),
        Value::Str(s) => out.string(py, s)?.into_any(),
        Value::List(items) => {
            let list = PyList::empty(py);
            for item in items {
                list.append(python_value(py, out, item)?)?;
            }
            list.into_any()
        }
        Value::Map(pairs) => pair_dict(py, out, pairs)?.into_any(),
        Value::Ref(text) => Bound::new(
            py,
            Ref {
                text: out.string(py, text)?.unbind(),
            },
        )?
        .into_any(),
    })
}

fn python_block<'py>(py: Python<'py>, out: Out, block: &Parsed<'_>) -> PyResult<Bound<'py, Block>> {
    let blocks = PyList::empty(py);
    for inner in &block.blocks {
        blocks.append(python_block(py, out, inner)?)?;
    }
    let labels = PyList::empty(py);
    for label in &block.labels {
        labels.append(out.string(py, label)?)?;
    }
    Bound::new(
        py,
        Block {
            kind: out.string(py, &block.kind)?.unbind(),
            labels: labels.unbind(),
            line: block.line,
            arguments: pair_dict(py, out, &block.arguments)?.unbind(),
            blocks: blocks.unbind(),
        },
    )
}

fn raise(failure: Failure, out: Out) -> PyErr {
    match failure {
        Failure::Syntax { message, line } => {
            // The names a message quotes are quoted as Python quotes them.
            let quote = |text: &str| {
                Python::attach(|py| {
                    out.string(py, text)
                        .and_then(|restored| restored.repr())
                        .map_or_else(
                            |_| format!("'{text}'"),
                            |r| r.to_string_lossy().into_owned(),
                        )
                })
            };
            HclFailure::new_err((crate::yaml::resolve_reprs(&message, quote), line))
        }
        Failure::Depth => {
            PyRecursionError::new_err(format!("nested more than {MAX_DEPTH} levels deep"))
        }
        Failure::TooLarge => PyMemoryError::new_err(format!("larger than {MAX_BYTES} bytes")),
        // The message of Python's own refusal, which a reader of files reports as it is.
        Failure::Digits { digits, limit } => PyValueError::new_err(format!(
            "Exceeds the limit ({limit} digits) for integer string conversion: value has \
             {digits} digits; use sys.set_int_max_str_digits() to increase the limit"
        )),
    }
}

/// The top-level blocks of an HCL file, read without the interpreter's lock. `max_digits` is the
/// most digits an integer may have (Python's limit, 0 for none).
#[pyfunction]
#[pyo3(signature = (text, max_digits=4300))]
pub fn hcl_parse<'py>(
    py: Python<'py>,
    text: &Bound<'py, PyString>,
    max_digits: usize,
) -> PyResult<Bound<'py, PyList>> {
    let limit = if max_digits == 0 {
        usize::MAX
    } else {
        max_digits
    };
    let (text, out) = text_of(text)?;
    let blocks = py
        .detach(|| super::parse(&text, limit))
        .map_err(|failure| raise(failure, out))?;
    let list = PyList::empty(py);
    for block in &blocks {
        list.append(python_block(py, out, block)?)?;
    }
    Ok(list)
}

/// Adds the exception, and gives `Block` and `Ref` what `@dataclass` gave them.
pub fn install<'py>(module: &Bound<'py, PyModule>) -> PyResult<()> {
    let py = module.py();
    module.add("HclFailure", py.get_type::<HclFailure>())?;
    let dataclasses = py.import("dataclasses")?;
    let field = dataclasses.getattr("field")?;
    let list = py.get_type::<PyList>();
    let dict = py.get_type::<PyDict>();
    let make = |name: &str, kind: &str, default: Option<&Bound<'py, PyAny>>| {
        spec(py, &field, &list, &dict, name, kind, default)
    };
    install_dataclass(py, module, "Ref", vec![make("text", "str", None)?], true)?;
    install_dataclass(
        py,
        module,
        "Block",
        vec![
            make("type", "str", None)?,
            make("labels", "list[str]", None)?,
            make("line", "int", None)?,
            make("arguments", "dict[str, Any]", Some(dict.as_any()))?,
            make("blocks", "list[Block]", Some(list.as_any()))?,
        ],
        false,
    )
}

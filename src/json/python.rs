//! JSON as Python values and back, for `konstruct.core.jsonio`: the reader's tape made into dicts,
//! lists, strs, ints, floats, bools and None ([`Convert`], which `Graph.read` uses too), and Python
//! values written by the encoder of `src/write/encode.rs`.
//!
//! What it reads is what orjson read: RFC 8259 in UTF-8, with no byte order mark, no lone
//! surrogate, no number that rounds to infinity, and containers nested at most 1,024 deep; an
//! integer outside 64 bits is the nearest float, and of a key given twice the last value is kept,
//! where the first was. Everything else is a `json.JSONDecodeError` that says where and why.

use std::path::PathBuf;

use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyList, PyString};

use super::tape::{Doc, Error, Kind, Number, Tape};
use crate::stack::deeper;
use crate::write::encode::Encoder;

/// Strings up to this many bytes are made once and shared while they keep their place in
/// [`Shared`]: keys, kinds, types, origins and values such as `direct`.
const SHORT: usize = 24;

/// The places in [`Shared`], a power of two.
const PLACES: usize = 1024;

/// Documents at least this long are parsed with the interpreter released, so other threads run.
const DETACHED: usize = 1 << 20;

/// One place in [`Shared`]: a short string's bytes and the str made of them.
struct Place {
    made: Option<Py<PyString>>,
    len: u8,
    bytes: [u8; SHORT],
}

/// The short strings already made, each in the place its bytes hash to: a string whose place
/// another holds is made again and takes it, so the table never grows, however many strings a
/// document holds, and costs one hash and one comparison a string.
#[derive(Default)]
pub(crate) struct Shared {
    /// Empty until the first short string is made.
    places: Vec<Place>,
}

impl Shared {
    /// The str of `raw`, the bytes of a short string with no escape, made by `make` unless its
    /// place holds it.
    fn get<'py>(
        &mut self,
        py: Python<'py>,
        raw: &[u8],
        make: impl FnOnce() -> Bound<'py, PyString>,
    ) -> Bound<'py, PyString> {
        if self.places.is_empty() {
            self.places = (0..PLACES)
                .map(|_| Place {
                    made: None,
                    len: 0,
                    bytes: [0; SHORT],
                })
                .collect();
        }
        let hash = crate::fnv::hash(crate::fnv::OFFSET_BASIS, raw);
        let place = &mut self.places[(hash ^ (hash >> 32)) as usize & (PLACES - 1)];
        if let Some(made) = &place.made
            && place.bytes[..usize::from(place.len)] == *raw
        {
            return made.bind(py).clone();
        }
        let made = make();
        place.len = raw.len() as u8;
        place.bytes[..raw.len()].copy_from_slice(raw);
        place.made = Some(made.clone().unbind());
        made
    }
}

/// Values on the tape as Python objects.
pub(crate) struct Convert<'py, 'a> {
    pub(crate) py: Python<'py>,
    pub(crate) doc: Doc<'a>,
    pub(crate) shared: &'a mut Shared,
}

impl<'py> Convert<'py, '_> {
    pub(crate) fn string(&mut self, value: usize) -> Bound<'py, PyString> {
        let raw = self.doc.raw(value);
        // The reader checked the text is UTF-8, so only memory can fail, which PyO3's own strs
        // panic on too.
        let make = || utf8_str(self.py, &self.doc.utf8(value)).expect("a str of checked UTF-8");
        if raw.len() > SHORT || self.doc.escaped(value) {
            return make();
        }
        self.shared.get(self.py, raw, make)
    }

    pub(crate) fn value(&mut self, value: usize) -> PyResult<Bound<'py, PyAny>> {
        let py = self.py;
        Ok(match self.doc.kind(value) {
            Kind::Object => deeper(|| self.object(value))?.into_any(),
            Kind::Array => deeper(|| self.list(value))?.into_any(),
            Kind::String => self.string(value).into_any(),
            Kind::Number => match self.doc.number(value) {
                Number::Int(n) => n.into_pyobject(py)?.into_any(),
                Number::UInt(n) => n.into_pyobject(py)?.into_any(),
                Number::Float(n) => PyFloat::new(py, n).into_any(),
            },
            Kind::True => PyBool::new(py, true).to_owned().into_any(),
            Kind::False => PyBool::new(py, false).to_owned().into_any(),
            Kind::Null => py.None().into_bound(py),
        })
    }

    pub(crate) fn object(&mut self, object: usize) -> PyResult<Bound<'py, PyDict>> {
        let dict = PyDict::new(self.py);
        for (key, value) in self.doc.members(object) {
            dict.set_item(self.string(key), self.value(value)?)?;
        }
        Ok(dict)
    }

    /// A list made at its length, each item put in its place as it is made.
    fn list(&mut self, array: usize) -> PyResult<Bound<'py, PyList>> {
        let len = self.doc.items(array).count();
        // SAFETY: the interpreter is attached; PyList_New returns a new list of `len` empty
        // places, or null with an exception set.
        let list = unsafe {
            Bound::from_owned_ptr_or_err(self.py, ffi::PyList_New(len as ffi::Py_ssize_t))?
                .cast_into_unchecked::<PyList>()
        };
        for (at, item) in self.doc.items(array).enumerate() {
            let value = self.value(item)?;
            // SAFETY: `at` is below the list's length, and PyList_SetItem takes the reference
            // `into_ptr` gives up, into a place that holds none. A list left with an empty place
            // by an error is released, which empty places allow.
            if unsafe {
                ffi::PyList_SetItem(list.as_ptr(), at as ffi::Py_ssize_t, value.into_ptr())
            } != 0
            {
                return Err(PyErr::fetch(self.py));
            }
        }
        Ok(list)
    }
}

/// A str of `utf8`, which the interpreter checks is UTF-8 as it decodes it.
fn utf8_str<'py>(py: Python<'py>, utf8: &[u8]) -> PyResult<Bound<'py, PyString>> {
    // SAFETY: the pointer and length are those of `utf8`, which lives across the call; the
    // interpreter returns a new str, or null with an exception set.
    unsafe {
        let made = ffi::PyUnicode_DecodeUTF8(
            utf8.as_ptr().cast(),
            utf8.len() as ffi::Py_ssize_t,
            c"strict".as_ptr(),
        );
        Ok(Bound::from_owned_ptr_or_err(py, made)?.cast_into_unchecked::<PyString>())
    }
}

/// `json.JSONDecodeError(message, doc, position)`.
fn decode_error_at(
    py: Python<'_>,
    message: &str,
    doc: &Bound<'_, PyAny>,
    position: usize,
) -> PyErr {
    let made = py
        .import("json")
        .and_then(|json| json.getattr("JSONDecodeError"))
        .and_then(|class| class.call1((message, doc, position)));
    match made {
        Ok(error) => PyErr::from_value(error),
        Err(error) => error,
    }
}

/// `json.JSONDecodeError` for `message` at byte `at` of `bytes`: the position is counted in
/// characters, as the standard library's decoder counts it.
pub(crate) fn decode_error(py: Python<'_>, bytes: &[u8], message: &str, at: usize) -> PyErr {
    let text = String::from_utf8_lossy(bytes);
    let position = String::from_utf8_lossy(&bytes[..at.min(bytes.len())])
        .chars()
        .count();
    decode_error_at(py, message, PyString::new(py, &text).as_any(), position)
}

/// Python's cyclic garbage collector, paused while values are made: they are new objects that
/// hold no cycles, and a collection every few thousand of them would walk every object made so
/// far again.
pub(crate) struct Paused(bool);

impl Paused {
    pub(crate) fn new(_py: Python<'_>) -> Self {
        // SAFETY: called with the interpreter attached (the `Python` token proves it); it only
        // switches the collector off and reports whether it was on.
        Self(unsafe { ffi::PyGC_Disable() } != 0)
    }
}

impl Drop for Paused {
    fn drop(&mut self) {
        if self.0 {
            // SAFETY: as in `new`; the value lives only while its maker holds the interpreter.
            unsafe {
                ffi::PyGC_Enable();
            }
        }
    }
}

/// Why a document gave no value.
enum Failed {
    /// It is not JSON.
    Syntax(Error),
    /// Making its values raised (memory ran out).
    Python(PyErr),
}

impl Failed {
    /// The error to raise, for a document that starts at byte `start` of `whole`.
    fn raise(self, py: Python<'_>, whole: &[u8], start: usize) -> PyErr {
        match self {
            Self::Syntax(error) => decode_error(py, whole, error.message, start + error.at),
            Self::Python(error) => error,
        }
    }
}

/// The value of the JSON document `bytes`, or why there is none.
fn parse<'py>(py: Python<'py>, bytes: &[u8]) -> Result<Bound<'py, PyAny>, Failed> {
    let tape = if bytes.len() >= DETACHED {
        py.detach(|| Tape::parse(bytes))
    } else {
        Tape::parse(bytes)
    };
    let tape = tape.map_err(Failed::Syntax)?;
    let _paused = Paused::new(py);
    let mut shared = Shared::default();
    Convert {
        py,
        doc: tape.doc(bytes),
        shared: &mut shared,
    }
    .value(0)
    .map_err(Failed::Python)
}

/// Parse JSON text, as a str or as UTF-8 in bytes, a bytearray or a memoryview.
///
/// Raises:
///     json.JSONDecodeError: The text is not JSON; the message says where and why.
#[pyfunction]
pub fn json_loads<'py>(data: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let py = data.py();
    let read = |bytes: &[u8]| parse(py, bytes).map_err(|failed| failed.raise(py, bytes, 0));
    if let Ok(text) = data.cast::<PyString>() {
        let Ok(utf8) = text.to_str() else {
            return Err(decode_error_at(
                py,
                "str is not valid UTF-8: surrogates not allowed",
                data,
                0,
            ));
        };
        read(utf8.as_bytes())
    } else if let Ok(bytes) = data.cast::<PyBytes>() {
        // bytes cannot change, so they are read where they are.
        read(bytes.as_bytes())
    } else if let Ok(array) = data.cast::<PyByteArray>() {
        read(&array.to_vec())
    } else if data.is_instance(&py.import("builtins")?.getattr("memoryview")?)? {
        let copied = data.call_method0("tobytes")?;
        read(copied.cast::<PyBytes>()?.as_bytes())
    } else {
        Err(decode_error_at(
            py,
            "Input must be bytes, bytearray, memoryview, or str",
            PyString::new(py, "").as_any(),
            0,
        ))
    }
}

/// The values of a JSON Lines file, one for each line that is not blank. A line is what ends at
/// a line feed, so a line separator inside a string (U+2028) is part of its line.
///
/// Raises:
///     OSError: The file cannot be read.
///     json.JSONDecodeError: A line is not JSON; the position is in the file.
#[pyfunction]
pub fn json_read_lines(py: Python<'_>, path: PathBuf) -> PyResult<Bound<'_, PyList>> {
    let bytes = py
        .detach(|| std::fs::read(&path))
        .map_err(|error| crate::write::files::os_error(py, &error, &path))?;
    let values = PyList::empty(py);
    let mut start = 0;
    for line in bytes.split(|&b| b == b'\n') {
        if !line.iter().all(u8::is_ascii_whitespace) {
            // An error's position is in the file, so its message names the line.
            let value = parse(py, line).map_err(|failed| failed.raise(py, &bytes, start))?;
            values.append(value)?;
        }
        start += line.len() + 1;
    }
    Ok(values)
}

/// `value` as JSON text: compact, or with `indent` two spaces a level; dict keys that are not
/// strs written as text, and with `sort_keys` each dict's members in the order of their keys;
/// `default` called for a value of a type JSON has no form for, and its answer written instead.
///
/// Raises:
///     TypeError: A value JSON has no form for and `default` gives none either, an int outside
///         64 bits, a str with a lone surrogate, or values nested more than 254 deep.
#[pyfunction]
#[pyo3(signature = (value, *, indent = false, sort_keys = false, default = None))]
pub fn json_dumps<'py>(
    value: &Bound<'py, PyAny>,
    indent: bool,
    sort_keys: bool,
    default: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyString>> {
    let py = value.py();
    let mut encoder = Encoder::with(indent, sort_keys, default);
    encoder.value(value, 0)?;
    // Every string written came from a str's UTF-8, so the text is UTF-8.
    utf8_str(py, &encoder.out)
}

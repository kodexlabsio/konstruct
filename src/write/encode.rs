//! Python values as JSON text, as orjson wrote them with `OPT_NON_STR_KEYS`: compact or indented
//! two spaces, keys in the order given or sorted, and `default` asked for a value JSON has no form
//! for. Every JSON text Konstruct makes from Python values is written here: `graph.json`
//! (`src/model/write.rs`), the facts of a world (`src/facts/`) and `konstruct.core.jsonio.dumps`.
//!
//! Which value is which follows orjson's rules, which the golden files and the compatibility corpus
//! hold: a str, an int, a list or a dict is written as what it is, and so is a subclass of one; a
//! float, a tuple, a date, a time, a datetime or a UUID only when it is exactly that type, and a
//! bool or None. Then an enum member is written as its value and a dataclass as an object of its
//! fields, but those whose names start with an underscore. Anything else is given to `default`,
//! whose answer is written in its place, or is a `TypeError`.

use pyo3::exceptions::PyTypeError;
use pyo3::ffi;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyType};

use super::{float, signed, string, unsigned};
use crate::stack::{deeper, deeper_at};

/// Objects and arrays nested deeper than this are refused, as orjson refused them.
const MAX_DEPTH: usize = 254;

/// The most calls of `default` within one another, as orjson allowed them: a `default` that
/// answers with what it was given is refused rather than called for ever.
const MAX_DEFAULTS: usize = 255;

/// The text of `text`: UTF-8, or a `TypeError` for a lone surrogate, as orjson refused it.
pub(crate) fn utf8<'a>(text: &'a Bound<'_, PyString>) -> PyResult<&'a str> {
    text.to_str().map_err(|_| surrogates())
}

fn surrogates() -> PyErr {
    PyTypeError::new_err("str is not valid UTF-8: surrogates not allowed")
}

fn too_deep() -> PyErr {
    PyTypeError::new_err("Recursion limit reached")
}

/// Python values as JSON text.
pub(crate) struct Encoder<'py> {
    pub(crate) out: Vec<u8>,
    /// Two spaces a level, each member and item on its own line; else no space at all.
    indent: bool,
    /// Each dict's members in the order of their keys' text; a dataclass's stay in field order.
    sort_keys: bool,
    /// What is asked for a value of a type JSON has no form for.
    default: Option<Bound<'py, PyAny>>,
    /// The calls of `default` the value being written is nested in.
    defaults: usize,
    /// Set when the fast walk met something that needs Python code to write, so that the value
    /// is written again the safe way.
    fallback: bool,
    /// Writing the safe way: containers are walked through PyO3's reference-counted iteration.
    safe: bool,
}

impl<'py> Encoder<'py> {
    /// The layout of `graph.json`: indented, members in the order given, nothing asked of
    /// `default`.
    pub(crate) fn indented() -> Self {
        Self::with(true, false, None)
    }

    pub(crate) fn with(indent: bool, sort_keys: bool, default: Option<Bound<'py, PyAny>>) -> Self {
        Self {
            out: Vec::with_capacity(256),
            indent,
            sort_keys,
            default,
            defaults: 0,
            fallback: false,
            safe: false,
        }
    }

    /// A line break and the indentation of `level`, when indented.
    pub(crate) fn line(&mut self, level: usize) {
        if self.indent {
            self.out.push(b'\n');
            self.out.resize(self.out.len() + 2 * level, b' ');
        }
    }

    /// A key and its separator.
    pub(crate) fn key(&mut self, key: &str) {
        string(&mut self.out, key.as_bytes());
        self.colon();
    }

    fn colon(&mut self) {
        if self.indent {
            self.out.extend_from_slice(b": ");
        } else {
            self.out.push(b':');
        }
    }

    /// `value`, inside containers nested `level` deep.
    pub(crate) fn value(&mut self, value: &Bound<'py, PyAny>, level: usize) -> PyResult<()> {
        if self.safe {
            return self.value_slow(value, level);
        }
        let start = self.out.len();
        // SAFETY: `value` keeps its object alive for the call, the interpreter is attached, and
        // the walk runs no Python code (see `raw`).
        match unsafe { self.raw(value.as_ptr(), level) } {
            Err(_) if self.fallback => {
                // Something in it needs Python code to write (a subclass, an enum, a date, a
                // dataclass, `default`), which could change the containers being walked: all of
                // it is written again through iteration that holds its own references.
                self.fallback = false;
                self.out.truncate(start);
                self.safe = true;
                let written = self.value_slow(value, level);
                self.safe = false;
                written
            }
            written => written,
        }
    }

    /// Stops the fast walk: what it met needs Python code to write.
    fn needs_python(&mut self) -> PyResult<()> {
        self.fallback = true;
        Err(PyTypeError::new_err("needs Python code"))
    }

    /// `object`, a borrowed reference, by its exact type, read through the C API with no
    /// reference counts touched: JSON's own types are one pointer comparison each. Anything
    /// else sets `fallback` and stops, as writing it runs Python code. The walk itself runs none
    /// (no object is released, called or compared in Python), so nothing it borrows can be
    /// changed or freed under it.
    ///
    /// # Safety
    ///
    /// `object` must be a valid object that stays alive for the call, and the interpreter must
    /// be attached.
    unsafe fn raw(&mut self, object: *mut ffi::PyObject, level: usize) -> PyResult<()> {
        // SAFETY: as the caller promises; the statics are the interpreter's own types.
        unsafe {
            let kind = ffi::Py_TYPE(object);
            if kind == &raw mut ffi::PyUnicode_Type {
                return self.raw_str(object);
            }
            if kind == &raw mut ffi::PyLong_Type {
                let mut overflow = 0;
                let n = ffi::PyLong_AsLongLongAndOverflow(object, &mut overflow);
                if overflow == 0 {
                    signed(&mut self.out, n);
                    return Ok(());
                }
                if overflow > 0 {
                    let big = ffi::PyLong_AsUnsignedLongLong(object);
                    if !(big == u64::MAX && !ffi::PyErr_Occurred().is_null()) {
                        unsigned(&mut self.out, big);
                        return Ok(());
                    }
                    ffi::PyErr_Clear();
                }
                return Err(PyTypeError::new_err("Integer exceeds 64-bit range"));
            }
            if kind == &raw mut ffi::PyDict_Type {
                return deeper_at(level, || self.raw_dict(object, level));
            }
            if kind == &raw mut ffi::PyList_Type {
                let len = ffi::PyList_Size(object);
                return deeper_at(level, || self.raw_items(object, len, level, true));
            }
            if kind == &raw mut ffi::PyBool_Type {
                self.out.extend_from_slice(if object == ffi::Py_True() {
                    b"true"
                } else {
                    b"false"
                });
                return Ok(());
            }
            if kind == &raw mut ffi::PyTuple_Type {
                let len = ffi::PyTuple_Size(object);
                return deeper_at(level, || self.raw_items(object, len, level, false));
            }
            if kind == &raw mut ffi::PyFloat_Type {
                float(&mut self.out, ffi::PyFloat_AsDouble(object));
                return Ok(());
            }
            if object == ffi::Py_None() {
                self.out.extend_from_slice(b"null");
                return Ok(());
            }
            self.needs_python()
        }
    }

    /// The UTF-8 of a str, Python's own buffer.
    ///
    /// # Safety
    ///
    /// `object` must be a str that stays alive, and unchanged, for as long as the slice is used.
    unsafe fn raw_utf8<'s>(object: *mut ffi::PyObject) -> PyResult<&'s [u8]> {
        let mut len: ffi::Py_ssize_t = 0;
        // SAFETY: `object` is a str, kept alive by the caller; the buffer is Python's own and
        // lives as long as the str.
        unsafe {
            let data = ffi::PyUnicode_AsUTF8AndSize(object, &mut len);
            if data.is_null() {
                ffi::PyErr_Clear();
                return Err(surrogates());
            }
            Ok(std::slice::from_raw_parts(data.cast(), len as usize))
        }
    }

    unsafe fn raw_str(&mut self, object: *mut ffi::PyObject) -> PyResult<()> {
        // SAFETY: `object` is a str kept alive by the caller, and the slice is used at once.
        string(&mut self.out, unsafe { Self::raw_utf8(object)? });
        Ok(())
    }

    unsafe fn raw_items(
        &mut self,
        list: *mut ffi::PyObject,
        len: ffi::Py_ssize_t,
        level: usize,
        is_list: bool,
    ) -> PyResult<()> {
        if level >= MAX_DEPTH {
            return Err(too_deep());
        }
        if len == 0 {
            self.out.extend_from_slice(b"[]");
            return Ok(());
        }
        self.out.push(b'[');
        for n in 0..len {
            if n > 0 {
                self.out.push(b',');
            }
            self.line(level + 1);
            // SAFETY: the index is in range; the item is borrowed and the list holds it.
            let item = unsafe {
                if is_list {
                    ffi::PyList_GetItem(list, n)
                } else {
                    ffi::PyTuple_GetItem(list, n)
                }
            };
            // SAFETY: as above.
            unsafe { self.raw(item, level + 1)? };
        }
        self.line(level);
        self.out.push(b']');
        Ok(())
    }

    /// A dict whose keys are all exact strs, each key and value borrowed as it comes: in
    /// insertion order, or in the order of the keys' text.
    unsafe fn raw_dict(&mut self, dict: *mut ffi::PyObject, level: usize) -> PyResult<()> {
        if level >= MAX_DEPTH {
            return Err(too_deep());
        }
        // SAFETY: `dict` is a dict kept alive by the caller.
        let size = unsafe { ffi::PyDict_Size(dict) };
        if size == 0 {
            self.out.extend_from_slice(b"{}");
            return Ok(());
        }
        let (mut position, mut key, mut value) = (0, std::ptr::null_mut(), std::ptr::null_mut());
        // The members first when they are to be sorted. PyDict_Next lends each key and value for
        // as long as the dict is not changed, which writing JSON does not do, and a str's UTF-8
        // lives as long as the str.
        let mut sorted: Vec<(&[u8], *mut ffi::PyObject)> = Vec::new();
        if self.sort_keys {
            sorted.reserve(size as usize);
            // SAFETY: as above.
            while unsafe { ffi::PyDict_Next(dict, &mut position, &mut key, &mut value) } != 0 {
                // SAFETY: as above.
                unsafe {
                    if ffi::Py_TYPE(key) != &raw mut ffi::PyUnicode_Type {
                        return self.needs_python();
                    }
                    sorted.push((Self::raw_utf8(key)?, value));
                }
            }
            sorted.sort_by(|a, b| a.0.cmp(b.0));
            position = 0;
        }
        self.out.push(b'{');
        let mut at = 0;
        loop {
            let (text, value) = if self.sort_keys {
                match sorted.get(at) {
                    Some(&member) => member,
                    None => break,
                }
            } else {
                // SAFETY: as above.
                if unsafe { ffi::PyDict_Next(dict, &mut position, &mut key, &mut value) } == 0 {
                    break;
                }
                // SAFETY: as above.
                unsafe {
                    if ffi::Py_TYPE(key) != &raw mut ffi::PyUnicode_Type {
                        return self.needs_python();
                    }
                    (Self::raw_utf8(key)?, value)
                }
            };
            if at > 0 {
                self.out.push(b',');
            }
            at += 1;
            self.line(level + 1);
            string(&mut self.out, text);
            self.colon();
            // SAFETY: as above.
            unsafe { self.raw(value, level + 1)? };
        }
        self.line(level);
        self.out.push(b'}');
        Ok(())
    }

    fn value_slow(&mut self, value: &Bound<'py, PyAny>, level: usize) -> PyResult<()> {
        let py = value.py();
        let kinds = Kinds::get(py)?;
        let class = value.get_type();
        if value.is_none() {
            self.out.extend_from_slice(b"null");
        } else if let Ok(text) = value.cast::<PyString>() {
            string(&mut self.out, utf8(text)?.as_bytes());
        } else if let Ok(flag) = value.cast::<PyBool>() {
            self.out
                .extend_from_slice(if flag.is_true() { b"true" } else { b"false" });
        } else if value.is_instance_of::<PyInt>() {
            integer(&mut self.out, value, "Integer exceeds 64-bit range")?;
        } else if let Ok(number) = value.cast_exact::<PyFloat>() {
            float(&mut self.out, number.value());
        } else if let Ok(list) = value.cast::<PyList>() {
            deeper_at(level, || self.items(list.iter(), list.len(), level))?;
        } else if let Ok(tuple) = value.cast_exact::<PyTuple>() {
            deeper_at(level, || self.items(tuple.iter(), tuple.len(), level))?;
        } else if let Ok(dict) = value.cast::<PyDict>() {
            let members = self.members(dict)?;
            deeper_at(level, || self.object(members, level))?;
        } else if let Some(text) = kinds.iso(value)? {
            string(&mut self.out, text.as_bytes());
        } else if class.is(kinds.uuid.bind(py)) {
            string(&mut self.out, utf8(&value.str()?)?.as_bytes());
        } else if class.get_type().is(kinds.enum_type.bind(py)) {
            // Its value, at the same depth.
            let inner = value.getattr(pyo3::intern!(py, "value"))?;
            deeper(|| self.value(&inner, level))?;
        } else if is_dataclass(&class)? {
            let fields = dataclass_fields(value, kinds)?;
            deeper_at(level, || self.object(fields, level))?;
        } else {
            self.unknown(value, level)?;
        }
        Ok(())
    }

    /// A value of a type JSON has no form for: what `default` answers for it, if it is given.
    fn unknown(&mut self, value: &Bound<'py, PyAny>, level: usize) -> PyResult<()> {
        let Some(default) = self.default.clone() else {
            return Err(not_serializable(value));
        };
        if self.defaults == MAX_DEFAULTS {
            return Err(PyTypeError::new_err(
                "default serializer exceeds recursion limit",
            ));
        }
        let answer = default.call1((value,)).map_err(|error| {
            let refused = not_serializable(value);
            refused.set_cause(value.py(), Some(error));
            refused
        })?;
        self.defaults += 1;
        let written = deeper(|| self.value(&answer, level));
        self.defaults -= 1;
        written
    }

    fn items(
        &mut self,
        items: impl Iterator<Item = Bound<'py, PyAny>>,
        len: usize,
        level: usize,
    ) -> PyResult<()> {
        if level >= MAX_DEPTH {
            return Err(too_deep());
        }
        if len == 0 {
            self.out.extend_from_slice(b"[]");
            return Ok(());
        }
        self.out.push(b'[');
        for (n, item) in items.enumerate() {
            if n > 0 {
                self.out.push(b',');
            }
            self.line(level + 1);
            self.value(&item, level + 1)?;
        }
        self.line(level);
        self.out.push(b']');
        Ok(())
    }

    /// A dict's members as the text of their keys, sorted when the keys are. A copy of the
    /// items: writing one may run Python code that changes the dict, and iterating a dict that
    /// changes size panics.
    fn members(&self, dict: &Bound<'py, PyDict>) -> PyResult<Vec<(Vec<u8>, Bound<'py, PyAny>)>> {
        let mut members = Vec::with_capacity(dict.len());
        for (key, value) in dict.iter() {
            members.push((key_text(&key)?, value));
        }
        if self.sort_keys {
            members.sort_by(|a, b| a.0.cmp(&b.0));
        }
        Ok(members)
    }

    /// An object of `members`, each key's text and its value, in the order given.
    fn object(&mut self, members: Vec<(Vec<u8>, Bound<'py, PyAny>)>, level: usize) -> PyResult<()> {
        if level >= MAX_DEPTH {
            return Err(too_deep());
        }
        if members.is_empty() {
            self.out.extend_from_slice(b"{}");
            return Ok(());
        }
        self.out.push(b'{');
        for (n, (key, value)) in members.into_iter().enumerate() {
            if n > 0 {
                self.out.push(b',');
            }
            self.line(level + 1);
            string(&mut self.out, &key);
            self.colon();
            self.value(&value, level + 1)?;
        }
        self.line(level);
        self.out.push(b'}');
        Ok(())
    }
}

/// An int in decimal, or `TypeError(message)` when it is outside 64 bits.
fn integer(out: &mut Vec<u8>, value: &Bound<'_, PyAny>, message: &'static str) -> PyResult<()> {
    if let Ok(n) = value.extract::<i64>() {
        signed(out, n);
    } else if let Ok(n) = value.extract::<u64>() {
        unsigned(out, n);
    } else {
        return Err(PyTypeError::new_err(message));
    }
    Ok(())
}

/// A dict key as the text it is written as: a str as it is, None, a bool, an int or a float as
/// the text its value would have (a float JSON has no number for as `null`), a date, a time, a
/// datetime or a UUID as it is written as a value, and an enum member as its value would be.
fn key_text(key: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    let py = key.py();
    let kinds = Kinds::get(py)?;
    let class = key.get_type();
    let mut out = Vec::new();
    if let Ok(text) = key.cast::<PyString>() {
        out.extend_from_slice(utf8(text)?.as_bytes());
    } else if key.is_none() {
        out.extend_from_slice(b"null");
    } else if let Ok(flag) = key.cast::<PyBool>() {
        out.extend_from_slice(if flag.is_true() { b"true" } else { b"false" });
    } else if key.is_instance_of::<PyInt>() {
        integer(
            &mut out,
            key,
            "Dict integer key must be within 64-bit range",
        )?;
    } else if let Ok(number) = key.cast_exact::<PyFloat>() {
        float(&mut out, number.value());
    } else if let Some(text) = kinds.iso(key)? {
        out.extend_from_slice(text.as_bytes());
    } else if class.is(kinds.uuid.bind(py)) {
        out.extend_from_slice(utf8(&key.str()?)?.as_bytes());
    } else if class.get_type().is(kinds.enum_type.bind(py)) {
        return key_text(&key.getattr(pyo3::intern!(py, "value"))?);
    } else {
        return Err(PyTypeError::new_err(
            "Dict key must a type serializable with OPT_NON_STR_KEYS",
        ));
    }
    Ok(out)
}

/// `TypeError` naming the type of `value`, as the interpreter names it in its own messages: with
/// its module for a type written in C, alone for a class written in Python or a builtin.
fn not_serializable(value: &Bound<'_, PyAny>) -> PyErr {
    let class = value.get_type();
    let name = (|| -> PyResult<String> {
        let name = class.name()?.to_string();
        // SAFETY: `class` is a type, alive for the call.
        let flags = unsafe { ffi::PyType_GetFlags(class.as_ptr().cast()) };
        if flags & ffi::Py_TPFLAGS_HEAPTYPE != 0 {
            return Ok(name);
        }
        let module = class.module()?.to_string();
        Ok(if module == "builtins" {
            name
        } else {
            format!("{module}.{}", class.qualname()?)
        })
    })()
    .unwrap_or_else(|_| "object".to_owned());
    PyTypeError::new_err(format!("Type is not JSON serializable: {name}"))
}

/// Whether a class is a dataclass itself, by its own `__dataclass_fields__`: a subclass that is
/// not one in its own right is not, as orjson read it.
fn is_dataclass(class: &Bound<'_, PyType>) -> PyResult<bool> {
    let py = class.py();
    class
        .getattr(pyo3::intern!(py, "__dict__"))?
        .contains(pyo3::intern!(py, "__dataclass_fields__"))
}

/// A dataclass instance's fields as an object's members, in order, but those whose names start
/// with an underscore: what its `__dict__` holds, or, for an instance with no `__dict__` or a
/// class with `__slots__`, its fields.
fn dataclass_fields<'py>(
    value: &Bound<'py, PyAny>,
    kinds: &Kinds,
) -> PyResult<Vec<(Vec<u8>, Bound<'py, PyAny>)>> {
    let py = value.py();
    let class = value.get_type();
    let slots = class
        .getattr(pyo3::intern!(py, "__dict__"))?
        .contains(pyo3::intern!(py, "__slots__"))?;
    let mut fields = Vec::new();
    let own = value
        .getattr(pyo3::intern!(py, "__dict__"))
        .ok()
        .filter(|_| !slots);
    if let Some(own) = own {
        for (name, field) in own.cast::<PyDict>()?.iter() {
            let name = name
                .cast::<PyString>()
                .map_err(|_| PyTypeError::new_err("Dict key must be str"))?;
            let text = utf8(name)?;
            if !text.starts_with('_') {
                fields.push((text.as_bytes().to_vec(), field));
            }
        }
        return Ok(fields);
    }
    let declared = value.getattr(pyo3::intern!(py, "__dataclass_fields__"))?;
    for (name, field) in declared.cast::<PyDict>()?.iter() {
        let kind = field.getattr(pyo3::intern!(py, "_field_type"))?;
        let name = name.cast_into::<PyString>()?;
        let text = utf8(&name)?;
        if kind.is(kinds.field.bind(py)) && !text.starts_with('_') {
            fields.push((text.as_bytes().to_vec(), value.getattr(&name)?));
        }
    }
    Ok(fields)
}

/// The types orjson knew beyond JSON's own, made once.
struct Kinds {
    /// `type(enum.Enum)`: an enum member's class has it as its own type.
    enum_type: Py<PyAny>,
    datetime: Py<PyAny>,
    date: Py<PyAny>,
    time: Py<PyAny>,
    uuid: Py<PyAny>,
    /// `dataclasses._FIELD`, what a field that is not a class or init-only variable is.
    field: Py<PyAny>,
}

impl Kinds {
    fn get(py: Python<'_>) -> PyResult<&'static Self> {
        static KINDS: PyOnceLock<Kinds> = PyOnceLock::new();
        KINDS.get_or_try_init(py, || {
            let datetime = py.import("datetime")?;
            Ok(Self {
                enum_type: py
                    .import("enum")?
                    .getattr("Enum")?
                    .get_type()
                    .into_any()
                    .unbind(),
                datetime: datetime.getattr("datetime")?.unbind(),
                date: datetime.getattr("date")?.unbind(),
                time: datetime.getattr("time")?.unbind(),
                uuid: py.import("uuid")?.getattr("UUID")?.unbind(),
                field: py.import("dataclasses")?.getattr("_FIELD")?.unbind(),
            })
        })
    }

    /// The ISO 8601 text of a value that is exactly a datetime, a date or a time, as orjson wrote
    /// it; None for any other.
    fn iso(&self, value: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
        let py = value.py();
        let class = value.get_type();
        let part = |name: &str| -> PyResult<i64> { value.getattr(name)?.extract() };
        let date = || -> PyResult<String> {
            Ok(format!(
                "{:04}-{:02}-{:02}",
                part("year")?,
                part("month")?,
                part("day")?
            ))
        };
        let clock = || -> PyResult<String> {
            Ok(format!(
                "{:02}:{:02}:{:02}",
                part("hour")?,
                part("minute")?,
                part("second")?
            ))
        };
        if class.is(self.date.bind(py)) {
            return Ok(Some(date()?));
        }
        if class.is(self.time.bind(py)) {
            if !value.getattr(pyo3::intern!(py, "tzinfo"))?.is_none() {
                return Err(PyTypeError::new_err(
                    "datetime.time must not have tzinfo set",
                ));
            }
            let mut text = clock()?;
            let micro = part("microsecond")?;
            if (10_000..100_000).contains(&micro) {
                // orjson left the leading zero off between 10,000 and 99,999 (a time such as
                // 00:00:00.010000 was written .10000), and the files hold what it wrote.
                text.push_str(&format!(".{micro}"));
            } else if micro != 0 {
                text.push_str(&format!(".{micro:06}"));
            }
            return Ok(Some(text));
        }
        if !class.is(self.datetime.bind(py)) {
            return Ok(None);
        }
        let mut text = format!("{}T{}", date()?, clock()?);
        let micro = part("microsecond")?;
        if micro != 0 {
            text.push_str(&format!(".{micro:06}"));
        }
        if value.getattr(pyo3::intern!(py, "tzinfo"))?.is_none() {
            return Ok(Some(text));
        }
        // A time zone with no offset is written as UTC. The offset is in whole minutes, rounded
        // up from 30 seconds, so a minute can reach 60 (+00:60); a negative one is a day less
        // some seconds, as timedelta holds it.
        let offset = value.call_method0(pyo3::intern!(py, "utcoffset"))?;
        let (days, seconds) = if offset.is_none() {
            (0, 0)
        } else {
            (
                offset.getattr("days")?.extract::<i64>()?,
                offset.getattr("seconds")?.extract::<i64>()?,
            )
        };
        if days == 0 && seconds == 0 {
            text.push_str("+00:00");
            return Ok(Some(text));
        }
        let (sign, seconds) = if days == -1 {
            ('-', 86_400 - seconds)
        } else {
            ('+', seconds)
        };
        let hours = seconds / 3600;
        let mut minutes = seconds / 60 % 60;
        if seconds - (minutes * 60 + hours * 3600) >= 30 {
            minutes += 1;
        }
        text.push_str(&format!("{sign}{hours:02}:{minutes:02}"));
        Ok(Some(text))
    }
}

/// Appends `value`, inside containers nested `level` deep, to `out` as compact JSON text, a value
/// JSON has no form for written as its `str`: as `jsonio.dumps(value, sort_keys=sort_keys,
/// default=str)` writes it. The facts of a world are written so.
pub(crate) fn append_compact(
    out: &mut Vec<u8>,
    value: &Bound<'_, PyAny>,
    sort_keys: bool,
    level: usize,
) -> PyResult<()> {
    let text = value.py().get_type::<PyString>().into_any();
    let mut encoder = Encoder::with(false, sort_keys, Some(text));
    encoder.out = std::mem::take(out);
    let written = encoder.value(value, level);
    *out = encoder.out;
    written
}

/// `value` as [`append_compact`] writes it.
pub(crate) fn compact(value: &Bound<'_, PyAny>, sort_keys: bool) -> PyResult<Vec<u8>> {
    let mut out = Vec::with_capacity(128);
    append_compact(&mut out, value, sort_keys, 0)?;
    Ok(out)
}

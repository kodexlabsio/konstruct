//! `konstruct._core`'s `Text` and `Style` and the `layout_*` functions behind
//! `konstruct.interfaces.layout`.

use pyo3::exceptions::{PyKeyError, PyTypeError};
use pyo3::prelude::*;
use pyo3::types::{PyString, PyTuple};

use super::{
    Branch, Cell, Piece, Run, Style as CoreStyle, TableOptions, Text as CoreText, UnknownRole,
};
use crate::keys;
use crate::python::{key, string};

/// A key as a Python string.
fn py<'py>(py: Python<'py>, value: &str) -> PyResult<Bound<'py, PyString>> {
    string(py, value)
}

fn run_pair<'py>(python: Python<'py>, run: &Run) -> PyResult<Bound<'py, PyTuple>> {
    PyTuple::new(python, [py(python, &run.value)?, py(python, &run.role)?])
}

fn unknown(error: UnknownRole) -> PyErr {
    PyKeyError::new_err(error.0)
}

/// What may be added to a text, owned.
enum Owned {
    Str(String),
    Run(String, String),
    Text(CoreText),
}

fn owned(item: &Bound<'_, PyAny>) -> PyResult<Owned> {
    if let Ok(text) = item.cast::<PyString>() {
        return Ok(Owned::Str(key(text)?.into_owned()));
    }
    if let Ok(pair) = item.cast::<PyTuple>() {
        let (value, role) = run(pair)?;
        return Ok(Owned::Run(value, role));
    }
    if let Ok(text) = item.extract::<PyRef<'_, Text>>() {
        return Ok(Owned::Text(text.inner.clone()));
    }
    Err(PyTypeError::new_err(format!(
        "a part of a text is a string, a (text, role) pair or a Text, not {}",
        item.get_type().name()?
    )))
}

fn run(pair: &Bound<'_, PyTuple>) -> PyResult<(String, String)> {
    if pair.len() != 2 {
        return Err(PyTypeError::new_err("a run is a (text, role) pair"));
    }
    let value = pair.get_item(0)?.cast_into::<PyString>()?;
    let role = pair.get_item(1)?.cast_into::<PyString>()?;
    Ok((key(&value)?.into_owned(), key(&role)?.into_owned()))
}

impl Owned {
    fn piece(&self) -> Piece<'_> {
        match self {
            Owned::Str(value) => Piece::Str(value),
            Owned::Run(value, role) => Piece::Run(value, role),
            Owned::Text(text) => Piece::Text(text),
        }
    }
}

fn cell(item: &Bound<'_, PyAny>) -> PyResult<Cell> {
    if item.is_none() {
        return Ok(Cell::Empty);
    }
    Ok(match owned(item)? {
        Owned::Str(value) => Cell::Str(value),
        Owned::Run(value, role) => Cell::Run(value, role),
        Owned::Text(text) => Cell::Text(text),
    })
}

fn cells(row: &Bound<'_, PyAny>) -> PyResult<Vec<Cell>> {
    row.try_iter()?.map(|item| cell(&item?)).collect()
}

/// A cell of a table that is written plain, which has no use for a role: of a `(text, role)` pair
/// only the text is read, as the piped table has always done.
fn plain_cell(item: &Bound<'_, PyAny>) -> PyResult<Cell> {
    if let Ok(pair) = item.cast::<PyTuple>() {
        let value = pair.get_item(0)?.cast_into::<PyString>()?;
        return Ok(Cell::Str(key(&value)?.into_owned()));
    }
    cell(item)
}

fn plain_cells(row: &Bound<'_, PyAny>) -> PyResult<Vec<Cell>> {
    row.try_iter()?.map(|item| plain_cell(&item?)).collect()
}

fn numbers(items: Option<&Bound<'_, PyAny>>) -> PyResult<Vec<i64>> {
    match items {
        None => Ok(Vec::new()),
        Some(items) => items.try_iter()?.map(|item| item?.extract()).collect(),
    }
}

fn text_of(item: &Bound<'_, PyAny>) -> PyResult<CoreText> {
    Ok(item.extract::<PyRef<'_, Text>>()?.inner.clone())
}

fn style_of(item: &Bound<'_, PyAny>) -> PyResult<CoreStyle> {
    Ok(item.extract::<PyRef<'_, Style>>()?.core())
}

fn lines(python: Python<'_>, found: Vec<CoreText>) -> PyResult<Vec<Py<Text>>> {
    found
        .into_iter()
        .map(|inner| Py::new(python, Text { inner }))
        .collect()
}

/// A text's `__reduce__`: the method that rebuilds it, and its runs, width and `whole`.
type Rebuilt<'py> = (Bound<'py, PyAny>, (Vec<Bound<'py, PyTuple>>, i64, bool));

/// A line, or part of one, as runs of text that each have a role (`''` for none). Its display
/// width is kept as runs are added, so measuring it costs nothing.
#[pyclass(module = "konstruct.interfaces.layout")]
pub struct Text {
    pub(crate) inner: CoreText,
}

#[pymethods]
impl Text {
    #[new]
    #[pyo3(signature = (*parts, whole=false))]
    fn new(parts: &Bound<'_, PyTuple>, whole: bool) -> PyResult<Self> {
        let mut inner = CoreText::new();
        for part in parts.iter() {
            inner.append(&owned(&part)?.piece());
        }
        inner.whole = whole;
        Ok(Self { inner })
    }

    /// Text from runs whose display width is already known.
    #[classmethod]
    #[pyo3(signature = (parts, width, whole=false))]
    fn joined(
        _class: &Bound<'_, pyo3::types::PyType>,
        parts: &Bound<'_, PyAny>,
        width: i64,
        whole: bool,
    ) -> PyResult<Self> {
        let mut runs = Vec::new();
        for part in parts.try_iter()? {
            let (value, role) = run(part?.cast::<PyTuple>()?)?;
            runs.push(Run::new(&value, &role));
        }
        let mut inner = CoreText::joined(runs, width);
        inner.whole = whole;
        Ok(Self { inner })
    }

    /// Unstyled text.
    #[classmethod]
    fn of(_class: &Bound<'_, pyo3::types::PyType>, value: &Bound<'_, PyString>) -> PyResult<Self> {
        Ok(Self {
            inner: CoreText::plain_of(&key(value)?),
        })
    }

    #[pyo3(signature = (part, role=None))]
    fn append(
        slf: &Bound<'_, Self>,
        part: &Bound<'_, PyAny>,
        role: Option<&Bound<'_, PyString>>,
    ) -> PyResult<Py<Self>> {
        // Read before the text is borrowed, so that a text may be added to itself.
        let part = owned(part)?;
        let role = match role {
            Some(role) => key(role)?.into_owned(),
            None => String::new(),
        };
        let mut this = slf.borrow_mut();
        match &part {
            Owned::Str(value) => this.inner.push(value, &role),
            other => this.inner.append(&other.piece()),
        }
        Ok(slf.clone().unbind())
    }

    fn __add__(&self, other: &Bound<'_, PyAny>) -> PyResult<Self> {
        let mut inner = CoreText::new();
        inner.append(&Piece::Text(&self.inner));
        inner.append(&owned(other)?.piece());
        Ok(Self { inner })
    }

    /// Copies and pickles rebuild the text from its runs, as the class it was written as did.
    fn __reduce__<'py>(slf: &Bound<'py, Self>) -> PyResult<Rebuilt<'py>> {
        let this = slf.borrow();
        let parts = this
            .inner
            .parts
            .iter()
            .map(|run| run_pair(slf.py(), run))
            .collect::<PyResult<_>>()?;
        let rebuild = slf.get_type().getattr("joined")?;
        Ok((rebuild, (parts, this.inner.width, this.inner.whole)))
    }

    fn __len__(&self) -> usize {
        usize::try_from(self.inner.width).unwrap_or(0)
    }

    fn __bool__(&self) -> bool {
        self.inner.is_truthy()
    }

    fn __repr__(&self, python: Python<'_>) -> PyResult<String> {
        let plain = py(python, &self.inner.plain())?;
        Ok(format!("Text({})", plain.repr()?))
    }

    #[getter]
    fn plain<'py>(&self, python: Python<'py>) -> PyResult<Bound<'py, PyString>> {
        py(python, &self.inner.plain())
    }

    #[getter]
    fn width(&self) -> i64 {
        self.inner.width
    }

    #[getter]
    fn get_whole(&self) -> bool {
        self.inner.whole
    }

    #[setter]
    fn set_whole(&mut self, whole: bool) {
        self.inner.whole = whole;
    }

    #[getter]
    fn parts<'py>(&self, python: Python<'py>) -> PyResult<Vec<Bound<'py, PyTuple>>> {
        self.inner
            .parts
            .iter()
            .map(|run| run_pair(python, run))
            .collect()
    }

    /// At most `width` columns, ending in `ellipsis` when anything was cut.
    fn truncate(
        slf: &Bound<'_, Self>,
        width: i64,
        ellipsis: &Bound<'_, PyString>,
    ) -> PyResult<Py<Self>> {
        let cut = slf.borrow().inner.truncate(width, &key(ellipsis)?);
        match cut {
            None => Ok(slf.clone().unbind()),
            Some(inner) => Py::new(slf.py(), Self { inner }),
        }
    }

    /// The text as words and spaces for wrapping.
    fn words<'py>(&self, python: Python<'py>) -> PyResult<Vec<Vec<Bound<'py, PyTuple>>>> {
        self.inner
            .words()
            .iter()
            .map(|word| word.iter().map(|run| run_pair(python, run)).collect())
            .collect()
    }
}

/// How lines become a string: whether to colour, whether to draw with Unicode, and the width to
/// fit (None for no limit).
#[pyclass(module = "konstruct.interfaces.layout", eq)]
#[derive(PartialEq, Eq)]
pub struct Style {
    colour: bool,
    unicode: bool,
    #[pyo3(get, set)]
    width: Option<i64>,
}

impl Style {
    fn core(&self) -> CoreStyle {
        CoreStyle {
            colour: self.colour,
            unicode: self.unicode,
            width: self.width,
        }
    }
}

#[pymethods]
impl Style {
    /// `colour` and `unicode` are read as the truth of what is given, as `if style.colour` did.
    #[new]
    #[pyo3(signature = (colour=None, unicode=None, width=None))]
    fn new(
        colour: Option<&Bound<'_, PyAny>>,
        unicode: Option<&Bound<'_, PyAny>>,
        width: Option<i64>,
    ) -> PyResult<Self> {
        let truth = |flag: Option<&Bound<'_, PyAny>>| flag.map_or(Ok(false), |f| f.is_truthy());
        Ok(Self {
            colour: truth(colour)?,
            unicode: truth(unicode)?,
            width,
        })
    }

    #[classmethod]
    fn plain(_class: &Bound<'_, pyo3::types::PyType>) -> Self {
        Self {
            colour: false,
            unicode: false,
            width: None,
        }
    }

    #[getter]
    fn get_colour(&self) -> bool {
        self.colour
    }

    #[setter]
    fn set_colour(&mut self, colour: &Bound<'_, PyAny>) -> PyResult<()> {
        self.colour = colour.is_truthy()?;
        Ok(())
    }

    #[getter]
    fn get_unicode(&self) -> bool {
        self.unicode
    }

    #[setter]
    fn set_unicode(&mut self, unicode: &Bound<'_, PyAny>) -> PyResult<()> {
        self.unicode = unicode.is_truthy()?;
        Ok(())
    }

    /// Copies and pickles rebuild the style from its fields, as the dataclass it was did.
    fn __reduce__<'py>(
        slf: &Bound<'py, Self>,
    ) -> (Bound<'py, pyo3::types::PyType>, (bool, bool, Option<i64>)) {
        let this = slf.borrow();
        (slf.get_type(), (this.colour, this.unicode, this.width))
    }

    fn glyph<'py>(&self, python: Python<'py>, name: &str) -> PyResult<Bound<'py, PyString>> {
        match self.core().glyph(name) {
            Some(glyph) => Ok(PyString::new(python, glyph)),
            None => Err(PyKeyError::new_err(name.to_owned())),
        }
    }

    fn paint<'py>(
        &self,
        python: Python<'py>,
        value: &Bound<'py, PyString>,
        role: &Bound<'py, PyString>,
    ) -> PyResult<Bound<'py, PyString>> {
        let painted = self
            .core()
            .paint(&key(value)?, &key(role)?)
            .map_err(unknown)?;
        py(python, &painted)
    }

    fn line<'py>(
        &self,
        python: Python<'py>,
        line: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyString>> {
        let shown = self.core().line(&text_of(line)?).map_err(unknown)?;
        py(python, &shown)
    }

    /// The lines as one string. On a terminal, a line still wider than the window is cut, so
    /// nothing wraps into the next line's columns.
    fn render<'py>(
        &self,
        python: Python<'py>,
        lines: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyString>> {
        let found: Vec<CoreText> = lines
            .try_iter()?
            .map(|line| text_of(&line?))
            .collect::<PyResult<_>>()?;
        let shown = self.core().render(&found).map_err(unknown)?;
        py(python, &shown)
    }

    /// `line` cut to the width, when there is one.
    fn fit(&self, python: Python<'_>, line: &Bound<'_, PyAny>) -> PyResult<Py<Text>> {
        let inner = self.core().fit(&text_of(line)?);
        Py::new(python, Text { inner })
    }

    fn __repr__(&self) -> String {
        let width = self
            .width
            .map_or_else(|| "None".to_owned(), |w| w.to_string());
        let flag = |on: bool| if on { "True" } else { "False" };
        format!(
            "Style(colour={}, unicode={}, width={width})",
            flag(self.colour),
            flag(self.unicode)
        )
    }
}

/// `value` with each control or formatting character as a space.
#[pyfunction]
pub(crate) fn layout_printable<'py>(
    python: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyString>> {
    let text = value.str()?;
    py(python, &super::printable(&key(&text)?))
}

/// The columns one character takes in a terminal.
#[pyfunction]
pub(crate) fn layout_char_width(char: &Bound<'_, PyString>) -> PyResult<i64> {
    let text = key(char)?;
    let mut points = text.chars().filter(|&c| c != keys::ESCAPE);
    match (points.next(), points.next()) {
        (Some(only), None) => Ok(super::char_width(only)),
        _ => Err(PyTypeError::new_err(
            "east_asian_width() argument must be a unicode character, not str",
        )),
    }
}

/// The columns `value` takes in a terminal.
#[pyfunction]
pub(crate) fn layout_width_of(value: &Bound<'_, PyString>) -> PyResult<i64> {
    Ok(super::width_of(&key(value)?))
}

/// The longest start of `value` that takes at most `width` columns.
#[pyfunction]
pub(crate) fn layout_cut<'py>(
    python: Python<'py>,
    value: &Bound<'py, PyString>,
    width: i64,
) -> PyResult<Bound<'py, PyString>> {
    py(python, super::cut(&key(value)?, width))
}

/// `value` padded with spaces to `width` columns.
#[pyfunction]
pub(crate) fn layout_pad<'py>(
    python: Python<'py>,
    value: &Bound<'py, PyString>,
    width: i64,
) -> PyResult<Bound<'py, PyString>> {
    py(python, &super::pad(&key(value)?, width))
}

/// Any cell as text.
#[pyfunction]
pub(crate) fn layout_text(python: Python<'_>, value: &Bound<'_, PyAny>) -> PyResult<Py<Text>> {
    if let Ok(same) = value.cast::<Text>() {
        return Ok(same.clone().unbind());
    }
    Py::new(
        python,
        Text {
            inner: super::text(&cell(value)?),
        },
    )
}

/// Any cell as a plain string.
#[pyfunction]
pub(crate) fn layout_plain_of<'py>(
    python: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyString>> {
    py(python, &super::plain_of(&cell(value)?))
}

/// The first line of a result: what it is, about what, and a few facts in parentheses.
#[pyfunction]
#[pyo3(signature = (title, subject, *meta))]
pub(crate) fn layout_header(
    python: Python<'_>,
    title: &Bound<'_, PyString>,
    subject: &Bound<'_, PyAny>,
    meta: &Bound<'_, PyTuple>,
) -> PyResult<Py<Text>> {
    let title = key(title)?;
    let subject = owned(subject)?;
    let mut facts = Vec::new();
    for fact in meta.iter() {
        if fact.is_truthy()? {
            facts.push(key(fact.cast::<PyString>()?)?.into_owned());
        }
    }
    let facts: Vec<&str> = facts.iter().map(String::as_str).collect();
    let subject = match &subject {
        Owned::Text(text) => Ok(text),
        Owned::Str(value) => Err(value.as_str()),
        Owned::Run(..) => return Err(PyTypeError::new_err("the subject is a string or a Text")),
    };
    let inner = super::header(&title, subject, &facts);
    Py::new(python, Text { inner })
}

#[pyfunction]
#[pyo3(signature = (title, count=None))]
pub(crate) fn layout_section(
    python: Python<'_>,
    title: &Bound<'_, PyString>,
    count: Option<i64>,
) -> PyResult<Py<Text>> {
    let inner = super::section(&key(title)?, count);
    Py::new(python, Text { inner })
}

/// A paragraph, wrapped to the width on a terminal and kept on one line otherwise.
#[pyfunction]
#[pyo3(signature = (style, value, *, indent=2, hanging=None, role=None))]
pub(crate) fn layout_paragraph(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    value: &Bound<'_, PyAny>,
    indent: i64,
    hanging: Option<i64>,
    role: Option<&Bound<'_, PyString>>,
) -> PyResult<Vec<Py<Text>>> {
    let style = style_of(style)?;
    let role = match role {
        Some(role) => key(role)?.into_owned(),
        None => String::new(),
    };
    let found = match owned(value)? {
        Owned::Text(text) => super::paragraph(&style, Ok(&text), indent, hanging),
        Owned::Str(value) => super::paragraph(&style, Err((&value, &role)), indent, hanging),
        Owned::Run(..) => return Err(PyTypeError::new_err("a paragraph is a string or a Text")),
    };
    lines(python, found)
}

/// `body` after `indent` spaces (or after `first`), broken at spaces to fit the width, with later
/// lines indented by `hanging`.
#[pyfunction]
#[pyo3(signature = (style, body, *, indent=0, hanging=0, first=None))]
pub(crate) fn layout_wrap(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    body: &Bound<'_, PyAny>,
    indent: i64,
    hanging: i64,
    first: Option<&Bound<'_, PyAny>>,
) -> PyResult<Vec<Py<Text>>> {
    let first = match first {
        Some(first) if !first.is_none() => Some(text_of(first)?),
        _ => None,
    };
    let found = super::wrap(
        &style_of(style)?,
        &text_of(body)?,
        indent,
        hanging,
        first.as_ref(),
    );
    lines(python, found)
}

/// Rows as aligned columns.
#[pyfunction]
#[pyo3(signature = (style, rows, *, indent=2, gap=2, right=None, flex=None, cap=Some(48), headers=None, drop=None))]
#[allow(clippy::too_many_arguments)]
pub(crate) fn layout_table(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    rows: &Bound<'_, PyAny>,
    indent: i64,
    gap: i64,
    right: Option<&Bound<'_, PyAny>>,
    flex: Option<i64>,
    cap: Option<i64>,
    headers: Option<&Bound<'_, PyAny>>,
    drop: Option<&Bound<'_, PyAny>>,
) -> PyResult<Vec<Py<Text>>> {
    let style = style_of(style)?;
    let plain = style.width.is_none() && !style.colour;
    let rows: Vec<Vec<Cell>> = rows
        .try_iter()?
        .map(|row| {
            if plain {
                plain_cells(&row?)
            } else {
                cells(&row?)
            }
        })
        .collect::<PyResult<_>>()?;
    let headers: Option<Vec<String>> = match headers {
        Some(headers) if !headers.is_none() => Some(
            headers
                .try_iter()?
                .map(|h| Ok(key(h?.cast::<PyString>()?)?.into_owned()))
                .collect::<PyResult<_>>()?,
        ),
        _ => None,
    };
    let right = numbers(right)?;
    let drop = numbers(drop)?;
    let options = TableOptions {
        indent,
        gap,
        right: &right,
        flex,
        cap,
        headers: headers.as_deref(),
        drop: &drop,
    };
    lines(python, super::table(&style, &rows, &options))
}

/// Keys and values: keys dim and aligned, values wrapped under themselves on a terminal.
#[pyfunction]
#[pyo3(signature = (style, rows, *, indent=2, width=None))]
pub(crate) fn layout_pairs(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    rows: &Bound<'_, PyAny>,
    indent: i64,
    width: Option<i64>,
) -> PyResult<Vec<Py<Text>>> {
    let style = style_of(style)?;
    let mut found = Vec::new();
    for row in rows.try_iter()? {
        let (name, value): (Bound<'_, PyString>, Bound<'_, PyAny>) = row?.extract()?;
        found.push((key(&name)?.into_owned(), cell(&value)?));
    }
    lines(python, super::pairs(&style, &found, indent, width))
}

/// A tree with box-drawing connectors (ASCII ones in plain text), its facts aligned.
#[pyfunction]
#[pyo3(signature = (style, root, *, indent=2, flex=None, drop=None))]
pub(crate) fn layout_tree(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    root: &Bound<'_, PyAny>,
    indent: i64,
    flex: Option<i64>,
    drop: Option<&Bound<'_, PyAny>>,
) -> PyResult<Vec<Py<Text>>> {
    let style = style_of(style)?;
    let drop = numbers(drop)?;
    // Depth first with a stack rather than recursion, so a deep lineage cannot hit the limit.
    let mut nodes: Vec<Branch> = Vec::new();
    let mut pending: Vec<(Bound<'_, PyAny>, Option<usize>)> = vec![(root.clone(), None)];
    while let Some((node, parent)) = pending.pop() {
        let index = nodes.len();
        nodes.push(Branch {
            label: cell(&node.getattr("label")?)?,
            facts: cells(&node.getattr("facts")?)?,
            children: Vec::new(),
        });
        if let Some(parent) = parent {
            nodes[parent].children.push(index);
        }
        let children: Vec<Bound<'_, PyAny>> = node
            .getattr("children")?
            .try_iter()?
            .collect::<PyResult<_>>()?;
        pending.extend(children.into_iter().rev().map(|child| (child, Some(index))));
    }
    lines(python, super::tree(&style, &nodes, indent, flex, &drop))
}

/// A coverage bar, drawn only on a colour terminal where it reads at a glance.
#[pyfunction]
#[pyo3(signature = (style, share, width=20))]
pub(crate) fn layout_bar(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    share: f64,
    width: i64,
) -> PyResult<Py<Text>> {
    let inner = super::bar(&style_of(style)?, share, width);
    Py::new(python, Text { inner })
}

/// A shell command to copy.
#[pyfunction]
#[pyo3(signature = (style, value, *, indent=2))]
pub(crate) fn layout_command(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    value: &Bound<'_, PyString>,
    indent: i64,
) -> PyResult<Vec<Py<Text>>> {
    lines(
        python,
        super::command(&style_of(style)?, &key(value)?, indent),
    )
}

fn highlighted(python: Python<'_>, value: &Bound<'_, PyString>) -> PyResult<CoreText> {
    let value_key = key(value)?;
    if value_key.contains('#') {
        // A relation labelled with a reading is named in words.
        let readable = python
            .import("konstruct.analysis.explain")?
            .getattr("readable")?
            .call1((value,))?
            .cast_into::<PyString>()?;
        return Ok(super::sql(&key(&readable)?));
    }
    Ok(super::sql(&value_key))
}

/// SQL with light highlighting: keywords and functions, and literals.
#[pyfunction]
pub(crate) fn layout_sql(python: Python<'_>, value: &Bound<'_, PyString>) -> PyResult<Py<Text>> {
    Py::new(
        python,
        Text {
            inner: highlighted(python, value)?,
        },
    )
}

/// `= <sql>`, highlighted, wrapped under itself on a terminal.
#[pyfunction]
#[pyo3(signature = (style, value, *, indent=2, lead=None))]
pub(crate) fn layout_formula(
    python: Python<'_>,
    style: &Bound<'_, PyAny>,
    value: &Bound<'_, PyString>,
    indent: i64,
    lead: Option<&Bound<'_, PyString>>,
) -> PyResult<Vec<Py<Text>>> {
    let lead = match lead {
        Some(lead) => key(lead)?.into_owned(),
        None => "= ".to_owned(),
    };
    let body = highlighted(python, value)?;
    lines(
        python,
        super::formula(&style_of(style)?, &body, indent, &lead),
    )
}

/// The palette: the escape codes of each role.
pub(crate) fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    let palette = pyo3::types::PyDict::new(module.py());
    for (role, code) in super::PALETTE {
        palette.set_item(role, code)?;
    }
    module.add("LAYOUT_PALETTE", palette)?;
    module.add("LAYOUT_UNICODE_VERSION", super::UNICODE_VERSION)
}

/// Gives `Style` what `@dataclass` gave it, so that `dataclasses.replace` and `fields` work on it.
pub(crate) fn install<'py>(module: &Bound<'py, PyModule>) -> PyResult<()> {
    use pyo3::types::{PyDict, PyList};
    let py = module.py();
    let field = py.import("dataclasses")?.getattr("field")?;
    let list = py.get_type::<PyList>();
    let dict = py.get_type::<PyDict>();
    let no: Bound<'py, PyAny> = false.into_pyobject(py)?.to_owned().into_any();
    let none: Bound<'py, PyAny> = py.None().into_bound(py);
    let spec = |name: &str, kind: &str, default: &Bound<'py, PyAny>| {
        crate::model::spec(py, &field, &list, &dict, name, kind, Some(default))
    };
    let fields = vec![
        spec("colour", "bool", &no)?,
        spec("unicode", "bool", &no)?,
        spec("width", "int | None", &none)?,
    ];
    crate::model::install_dataclass(py, module, "Style", fields, false)
}

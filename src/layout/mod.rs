//! The terminal's visual language: styled text, tables, trees, key and value blocks and SQL.
//!
//! Everything here builds lines of [`Text`], runs of characters with a role each, and a [`Style`]
//! turns them into a string. The same lines render three ways:
//!
//! * plain, for pipes, files and `str(result)`: no escape codes, ASCII connectors, and no
//!   truncation or wrapping, so output is stable for `grep` and diffs;
//! * Unicode without colour, on a terminal with `NO_COLOR` or `--no-color`;
//! * colour, on a terminal: a small semantic palette of the sixteen ANSI colours.
//!
//! On a terminal, tables and trees fit the window: the column marked flexible is cut with an
//! ellipsis, and paragraphs and formulas wrap with a hanging indent. Widths are display widths, so
//! East Asian wide characters count as two columns.
//!
//! Text is a key of [`crate::keys`], so a lone surrogate in a name from a repository is kept: each
//! escape counts as the one character it stands for.

use std::borrow::Cow;
use std::cell::RefCell;
use std::collections::HashMap;
use std::sync::{Arc, OnceLock};

use regex::Regex;

use crate::keys::{self, ESCAPE};
use crate::pysyntax::text::{is_space, strip};

#[cfg(feature = "python")]
pub(crate) mod python;
mod tables;

pub use tables::UNICODE_VERSION;

/// Roles, not colours: renderers say what a piece of text is, and the palette says how it looks.
pub const PALETTE: [(&str, &str); 12] = [
    ("title", "1"),
    ("subject", "1;36"),
    ("strong", "1"),
    ("accent", "36"),
    ("dim", "2"),
    ("ok", "32"),
    ("warn", "33"),
    ("error", "31"),
    ("bad", "1;31"),
    ("good", "1;32"),
    ("keyword", "35"),
    ("literal", "32"),
];

/// The glyphs of a name, drawn with Unicode and in ASCII.
pub fn glyphs(name: &str) -> Option<(&'static str, &'static str)> {
    Some(match name {
        "branch" => ("├─ ", "|- "),
        "last" => ("└─ ", "`- "),
        "pipe" => ("│  ", "|  "),
        "blank" => ("   ", "   "),
        "ellipsis" => ("…", "..."),
        "arrow" => ("→", "->"),
        "down" => ("↓", "v"),
        "up" => ("↑", "^"),
        "bar" => ("━", "#"),
        "bar_empty" => ("─", "."),
        "dot" => ("·", "-"),
        "continue" => (" \\", " \\"),
        _ => return None,
    })
}

fn within(table: &[(u32, u32)], point: u32) -> bool {
    table
        .binary_search_by(|&(low, high)| {
            if point < low {
                std::cmp::Ordering::Greater
            } else if point > high {
                std::cmp::Ordering::Less
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

/// The columns one character takes in a terminal: two for East Asian wide and full-width
/// characters, none for combining marks and controls, one otherwise. The character that starts an
/// escape of [`keys`] takes none, so an escape is the one column of the surrogate it stands for.
pub fn char_width(c: char) -> i64 {
    if c == ESCAPE {
        return 0;
    }
    let point = u32::from(c);
    if (0x20..0x7F).contains(&point) {
        return 1;
    }
    if within(&tables::WIDE, point) {
        2
    } else if within(&tables::NARROW, point) {
        0
    } else {
        1
    }
}

/// The columns `value` takes in a terminal.
pub fn width_of(value: &str) -> i64 {
    if value.is_ascii() {
        return value.len() as i64;
    }
    value.chars().map(char_width).sum()
}

/// `value` with each control or formatting character (a newline, an ANSI escape, a bidirectional
/// override) as a space: a value read from a file or from the data cannot move the cursor, colour
/// the terminal or start a line of its own.
pub fn printable(value: &str) -> String {
    value
        .chars()
        .map(|c| {
            if c.is_ascii() {
                if c.is_ascii_control() { ' ' } else { c }
            } else if within(&tables::BLANK, u32::from(c)) {
                ' '
            } else {
                c
            }
        })
        .collect()
}

/// The longest start of `value` that takes at most `width` columns.
pub fn cut(value: &str, width: i64) -> &str {
    if value.is_ascii() {
        // Python's slice `value[:width]`: a negative width leaves out that many from the end.
        let length = value.len() as i64;
        let end = if width < 0 {
            (length + width).max(0)
        } else {
            width.min(length)
        };
        return &value[..end as usize];
    }
    let mut taken = 0_i64;
    let mut start = 0;
    for (index, char) in value.char_indices() {
        if char == ESCAPE {
            start = index;
            continue;
        }
        let at = if index > 0 && value[..index].ends_with(ESCAPE) {
            start
        } else {
            index
        };
        taken += char_width(char);
        if taken > width {
            return &value[..at];
        }
    }
    value
}

/// `value` padded with spaces to `width` columns.
pub fn pad(value: &str, width: i64) -> String {
    let missing = (width - width_of(value)).max(0) as usize;
    format!("{value}{}", " ".repeat(missing))
}

/// `' ' * count`, which is empty for a negative count.
pub fn spaces(count: i64) -> String {
    " ".repeat(count.max(0) as usize)
}

/// A role, shared with every other run of the same one.
pub fn role(name: &str) -> Arc<str> {
    thread_local! {
        static SEEN: RefCell<HashMap<Box<str>, Arc<str>>> = RefCell::new(HashMap::new());
    }
    if name.is_empty() {
        static EMPTY: OnceLock<Arc<str>> = OnceLock::new();
        return EMPTY.get_or_init(|| Arc::from("")).clone();
    }
    SEEN.with(|seen| {
        let mut seen = seen.borrow_mut();
        if let Some(found) = seen.get(name) {
            return found.clone();
        }
        let made: Arc<str> = Arc::from(name);
        if seen.len() < 256 {
            seen.insert(name.into(), made.clone());
        }
        made
    })
}

/// A run of text and its role (empty for none).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Run {
    pub value: String,
    pub role: Arc<str>,
}

impl Run {
    pub fn new(value: &str, role_name: &str) -> Self {
        Self {
            value: value.to_owned(),
            role: role(role_name),
        }
    }

    fn plain(value: &str) -> Self {
        Self::new(value, "")
    }
}

/// A line, or part of one, as runs of text that each have a role. Its display width is kept as
/// runs are added.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Text {
    pub parts: Vec<Run>,
    pub width: i64,
    /// Never cut to the width: a command to copy, say, which is broken another way.
    pub whole: bool,
}

/// What may be added to a [`Text`].
pub enum Piece<'a> {
    Str(&'a str),
    Run(&'a str, &'a str),
    Text(&'a Text),
}

impl Text {
    pub fn new() -> Self {
        Self::default()
    }

    /// Text of the given pieces.
    pub fn of(pieces: &[Piece<'_>]) -> Self {
        let mut made = Self::new();
        for piece in pieces {
            made.append(piece);
        }
        made
    }

    /// Unstyled text.
    pub fn plain_of(value: &str) -> Self {
        let mut made = Self::new();
        if !value.is_empty() {
            made.parts.push(Run::plain(value));
            made.width = width_of(value);
        }
        made
    }

    /// Unstyled text that is already a string of its own.
    pub fn owned_plain(value: String) -> Self {
        let mut made = Self::new();
        if !value.is_empty() {
            made.width = width_of(&value);
            made.parts.push(Run {
                value,
                role: role(""),
            });
        }
        made
    }

    /// Text from runs whose display width is already known.
    pub fn joined(parts: Vec<Run>, width: i64) -> Self {
        Self {
            parts,
            width,
            whole: false,
        }
    }

    pub fn append(&mut self, piece: &Piece<'_>) {
        match piece {
            Piece::Str(value) => self.push(value, ""),
            Piece::Run(value, role_name) => self.push(value, role_name),
            Piece::Text(other) => {
                self.parts.extend(other.parts.iter().cloned());
                self.width += other.width;
            }
        }
    }

    /// A run, left out when it is empty.
    pub fn push(&mut self, value: &str, role_name: &str) {
        if !value.is_empty() {
            self.parts.push(Run::new(value, role_name));
            self.width += width_of(value);
        }
    }

    fn push_run(&mut self, run: Run) {
        if !run.value.is_empty() {
            self.width += width_of(&run.value);
            self.parts.push(run);
        }
    }

    pub fn is_truthy(&self) -> bool {
        self.width > 0 || self.parts.iter().any(|run| !run.value.is_empty())
    }

    pub fn plain(&self) -> String {
        self.parts.iter().map(|run| run.value.as_str()).collect()
    }

    /// At most `width` columns, ending in `ellipsis` when anything was cut; `None` when nothing
    /// was.
    pub fn truncate(&self, width: i64, ellipsis: &str) -> Option<Text> {
        if self.width <= width {
            return None;
        }
        let mut keep = (width - width_of(ellipsis)).max(0);
        let mut out = Text::new();
        for run in &self.parts {
            if keep <= 0 {
                break;
            }
            let piece = cut(&run.value, keep);
            out.push(piece, &run.role);
            keep -= width_of(piece);
        }
        let last = out.parts.last().map_or("", |run| &*run.role);
        let last = if last.is_empty() { "dim" } else { last }.to_owned();
        out.push(ellipsis, &last);
        Some(out)
    }

    /// The text as words and spaces for wrapping. A word is every run of non-space characters
    /// between spaces, whatever roles it spans, so a line never breaks inside a word where its
    /// colour changes; a space is a one-item list whose text is blank.
    pub fn words(&self) -> Vec<Vec<Run>> {
        let mut out: Vec<Vec<Run>> = Vec::new();
        let mut joining = false;
        for run in &self.parts {
            let mut rest = run.value.as_str();
            while !rest.is_empty() {
                let space = rest.chars().next().is_some_and(is_space);
                let end = rest.find(|c| is_space(c) != space).unwrap_or(rest.len());
                let (piece, after) = rest.split_at(end);
                rest = after;
                if space {
                    // Spaces are kept as written; a line break inside a run counts as one space.
                    let shown = if piece.contains('\n') { " " } else { piece };
                    out.push(vec![Run {
                        value: shown.to_owned(),
                        role: run.role.clone(),
                    }]);
                    joining = false;
                } else if joining {
                    out.last_mut().expect("a word was begun").push(Run {
                        value: piece.to_owned(),
                        role: run.role.clone(),
                    });
                } else {
                    out.push(vec![Run {
                        value: piece.to_owned(),
                        role: run.role.clone(),
                    }]);
                    joining = true;
                }
            }
        }
        out
    }

    fn rstrip(mut self) -> Self {
        while let Some(last) = self.parts.last() {
            if !strip(&last.value).is_empty() {
                break;
            }
            let run = self.parts.pop().expect("a last run");
            self.width -= width_of(&run.value);
        }
        if let Some(last) = self.parts.last_mut() {
            let stripped = last.value.trim_end_matches(is_space).to_owned();
            self.width -= width_of(&last.value) - width_of(&stripped);
            last.value = stripped;
        }
        self
    }
}

/// A table cell: a string, a `(text, role)` pair, text, or nothing.
#[derive(Debug, Clone)]
pub enum Cell {
    Str(String),
    Run(String, String),
    Text(Text),
    Empty,
}

impl Cell {
    fn is_truthy(&self) -> bool {
        match self {
            Cell::Str(value) => !value.is_empty(),
            Cell::Run(..) => true,
            Cell::Text(text) => text.is_truthy(),
            Cell::Empty => false,
        }
    }
}

/// A cell is one line: newlines in a description would break the columns.
pub fn one_line(value: &str) -> String {
    if value.contains('\n') {
        value
            .split(is_space)
            .filter(|w| !w.is_empty())
            .collect::<Vec<_>>()
            .join(" ")
    } else {
        value.to_owned()
    }
}

/// Any cell as text.
pub fn text(value: &Cell) -> Text {
    match value {
        Cell::Text(text) => text.clone(),
        Cell::Run(value, role_name) => Text::of(&[Piece::Run(value, role_name)]),
        Cell::Str(value) => Text::of(&[Piece::Str(&one_line(value))]),
        Cell::Empty => Text::new(),
    }
}

/// Any cell as a plain string.
pub fn plain_of(value: &Cell) -> String {
    match value {
        Cell::Text(text) => text.plain(),
        Cell::Run(value, _) | Cell::Str(value) => one_line(value),
        Cell::Empty => String::new(),
    }
}

/// How lines become a string: whether to colour, whether to draw with Unicode, and the width to
/// fit (`None` for no limit).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Style {
    pub colour: bool,
    pub unicode: bool,
    pub width: Option<i64>,
}

/// A role that is not in the palette.
#[derive(Debug, PartialEq, Eq)]
pub struct UnknownRole(pub String);

impl Style {
    pub fn glyph(&self, name: &str) -> Option<&'static str> {
        glyphs(name).map(|(fancy, ascii)| if self.unicode { fancy } else { ascii })
    }

    fn glyph_of(&self, name: &str) -> &'static str {
        self.glyph(name).expect("a glyph the layout names")
    }

    pub fn paint(&self, value: &str, role_name: &str) -> Result<String, UnknownRole> {
        if !self.colour || role_name.is_empty() || value.is_empty() {
            return Ok(value.to_owned());
        }
        let mut codes = Vec::new();
        for name in role_name.split('+') {
            let code = PALETTE.iter().find(|(known, _)| *known == name);
            codes.push(code.ok_or_else(|| UnknownRole(name.to_owned()))?.1);
        }
        Ok(format!("\x1b[{}m{value}\x1b[0m", codes.join(";")))
    }

    pub fn line(&self, line: &Text) -> Result<String, UnknownRole> {
        // Names, paths and warnings in a line are the repository's text, so a control character
        // in one reaches the terminal as a space.
        if !self.colour {
            return Ok(printable(&line.plain())
                .trim_end_matches(is_space)
                .to_owned());
        }
        let mut out = String::new();
        for run in &line.parts {
            out.push_str(&self.paint(&printable(&run.value), &run.role)?);
        }
        Ok(out.trim_end_matches(is_space).to_owned())
    }

    /// The lines as one string. On a terminal, a line still wider than the window is cut, so
    /// nothing wraps into the next line's columns.
    pub fn render(&self, lines: &[Text]) -> Result<String, UnknownRole> {
        let mut out = Vec::with_capacity(lines.len());
        for line in lines {
            out.push(match self.width {
                Some(_) if !line.whole => self.line(&self.fit(line))?,
                _ => self.line(line)?,
            });
        }
        Ok(out.join("\n"))
    }

    /// `line` cut to the width, when there is one.
    pub fn fit(&self, line: &Text) -> Text {
        let Some(width) = self.width else {
            return line.clone();
        };
        line.truncate(width, self.glyph_of("ellipsis"))
            .unwrap_or_else(|| line.clone())
    }
}

// Blocks

/// The first line of a result: what it is, about what, and a few facts in parentheses.
pub fn header(title: &str, subject: Result<&Text, &str>, meta: &[&str]) -> Text {
    let mut line = Text::new();
    if !title.is_empty() {
        line.push(title, "title");
        line.push(" ", "");
    }
    match subject {
        Ok(text) => line.append(&Piece::Text(text)),
        Err(value) => line.push(value, "subject"),
    }
    let facts: Vec<&str> = meta.iter().copied().filter(|m| !m.is_empty()).collect();
    if !facts.is_empty() {
        line.push(&format!(" ({})", facts.join(", ")), "dim");
    }
    line
}

pub fn section(title: &str, count: Option<i64>) -> Text {
    let mut line = Text::of(&[Piece::Run(title, "title")]);
    if let Some(count) = count {
        line.push(&format!(" ({count})"), "dim");
    }
    line
}

/// A paragraph, wrapped to the width on a terminal and kept on one line otherwise.
pub fn paragraph(
    style: &Style,
    body: Result<&Text, (&str, &str)>,
    indent: i64,
    hanging: Option<i64>,
) -> Vec<Text> {
    let made;
    let body = match body {
        Ok(text) => text,
        Err((value, role_name)) => {
            let joined = value
                .split(is_space)
                .filter(|w| !w.is_empty())
                .collect::<Vec<_>>()
                .join(" ");
            made = Text::of(&[Piece::Run(&joined, role_name)]);
            &made
        }
    };
    wrap(style, body, indent, hanging.unwrap_or(indent), None)
}

/// `body` after `indent` spaces (or after `first`), broken at spaces to fit the width, with later
/// lines indented by `hanging`.
pub fn wrap(
    style: &Style,
    body: &Text,
    indent: i64,
    hanging: i64,
    first: Option<&Text>,
) -> Vec<Text> {
    let lead = match first {
        Some(first) => first.clone(),
        None => Text::plain_of(&spaces(indent)),
    };
    let fits = style
        .width
        .is_none_or(|width| lead.width + body.width <= width);
    if fits {
        let mut line = lead;
        line.append(&Piece::Text(body));
        line.whole = false;
        return vec![line];
    }
    let width = style.width.expect("a width");
    let room = width.max(lead.width + 20);
    let mut lines = Vec::new();
    let mut current = Text::of(&[Piece::Text(&lead)]);
    let mut empty = true;
    for word in body.words() {
        if word[0].value.chars().next().is_some_and(is_space) {
            if !empty {
                current.push_run(word[0].clone());
            }
            continue;
        }
        let size: i64 = word.iter().map(|run| width_of(&run.value)).sum();
        if !empty && current.width + size > room {
            lines.push(current.rstrip());
            current = Text::plain_of(&spaces(hanging));
        }
        for run in word {
            current.push_run(run);
        }
        empty = false;
    }
    lines.push(current.rstrip());
    lines
}

fn runs_of(cell: &Cell) -> (Vec<Run>, i64) {
    match cell {
        Cell::Text(text) => (text.parts.clone(), text.width),
        Cell::Run(value, role_name) => run_of(&one_line(value), role_name),
        Cell::Str(value) => run_of(&one_line(value), ""),
        Cell::Empty => (Vec::new(), 0),
    }
}

fn run_of(value: &str, role_name: &str) -> (Vec<Run>, i64) {
    let runs = if value.is_empty() {
        Vec::new()
    } else {
        vec![Run::new(value, role_name)]
    };
    (runs, width_of(value))
}

fn column_width(sizes: &[i64], cap: Option<i64>, uncapped: bool) -> i64 {
    let fitting = sizes
        .iter()
        .copied()
        .filter(|&n| cap.is_none_or(|cap| uncapped || n <= cap))
        .max();
    fitting.unwrap_or_else(|| cap.unwrap_or(0))
}

/// Settings of a table.
pub struct TableOptions<'a> {
    pub indent: i64,
    pub gap: i64,
    pub right: &'a [i64],
    pub flex: Option<i64>,
    pub cap: Option<i64>,
    pub headers: Option<&'a [String]>,
    pub drop: &'a [i64],
}

/// Rows as aligned columns.
///
/// `right` lists the columns aligned right (numbers). On a terminal too narrow for the table, the
/// columns in `drop` are left out first, in that order, and then the `flex` column (by default
/// the last) is cut to fit. A cell longer than `cap` does not widen its column; it overflows
/// instead, so one long name does not push every row to the right.
pub fn table(style: &Style, rows: &[Vec<Cell>], options: &TableOptions<'_>) -> Vec<Text> {
    if rows.is_empty() {
        return Vec::new();
    }
    if style.width.is_none() && !style.colour {
        return plain_cells(rows, options);
    }
    let TableOptions {
        indent,
        gap,
        right,
        flex,
        cap,
        headers,
        drop,
    } = *options;
    let mut cells: Vec<Vec<(Vec<Run>, i64)>> = rows
        .iter()
        .map(|row| row.iter().map(runs_of).collect())
        .collect();
    if let Some(headers) = headers {
        cells.insert(
            0,
            headers
                .iter()
                .map(|h| (vec![Run::new(h, "dim")], width_of(h)))
                .collect(),
        );
    }
    let count = cells.iter().map(Vec::len).max().unwrap_or(0);
    for row in &mut cells {
        row.resize(count, (Vec::new(), 0));
    }
    let sizes: Vec<Vec<i64>> = (0..count)
        .map(|i| cells.iter().map(|row| row[i].1).collect())
        .collect();
    // Columns that are empty in every row are left out, so optional facts leave no gaps.
    let mut keep: Vec<i64> = (0..count as i64)
        .filter(|&i| sizes[i as usize].iter().any(|&n| n != 0))
        .collect();
    if keep.is_empty() {
        return cells.iter().map(|_| Text::new()).collect();
    }
    let flex = match flex {
        Some(flex) if keep.contains(&flex) => flex,
        _ => *keep.last().expect("a column"),
    };
    let measure = |columns: &[i64]| -> Vec<i64> {
        // The flexible column is cut to the room left, not to the cap.
        columns
            .iter()
            .map(|&i| column_width(&sizes[i as usize], cap, right.contains(&i) || i == flex))
            .collect()
    };
    let position = |keep: &[i64], column: i64| keep.iter().position(|&i| i == column);
    let mut widths = measure(&keep);
    if let Some(limit) = style.width {
        for &column in drop {
            // Columns go only while the flexible one would be cut to less than a useful width.
            let at = position(&keep, flex).expect("the flexible column");
            let others: i64 = widths
                .iter()
                .enumerate()
                .filter(|&(j, _)| j != at)
                .map(|(_, w)| w + gap)
                .sum();
            let room = limit - indent - others;
            if room >= widths[at].min(28) {
                break;
            }
            if column != flex
                && let Some(found) = position(&keep, column)
            {
                keep.remove(found);
                widths = measure(&keep);
            }
        }
        let at = position(&keep, flex).expect("the flexible column");
        let others: i64 = widths
            .iter()
            .enumerate()
            .filter(|&(j, _)| j != at)
            .map(|(_, w)| w + gap)
            .sum();
        let fixed = indent + others;
        widths[at] = widths[at].min(limit - fixed).max(8);
    }
    let flex_at = position(&keep, flex).expect("the flexible column");
    let right_at: Vec<usize> = keep
        .iter()
        .enumerate()
        .filter(|&(_, i)| right.contains(i))
        .map(|(j, _)| j)
        .collect();
    let ellipsis = style.glyph_of("ellipsis");
    let mut lines = Vec::with_capacity(cells.len());
    for full in &cells {
        let row: Vec<&(Vec<Run>, i64)> = keep.iter().map(|&i| &full[i as usize]).collect();
        let last = row.iter().rposition(|(_, size)| *size != 0);
        let mut parts = vec![Run::plain(&spaces(indent))];
        let mut total = indent;
        if let Some(last) = last {
            for j in 0..=last {
                let (mut runs, mut size) = (row[j].0.clone(), row[j].1);
                if style.width.is_some() && j == flex_at && size > widths[j] {
                    let whole = Text {
                        parts: runs.clone(),
                        width: size,
                        whole: false,
                    };
                    // Built as `Text(*runs)`, which leaves out the empty runs.
                    let mut rebuilt = Text::new();
                    for run in &whole.parts {
                        rebuilt.push(&run.value, &run.role);
                    }
                    let shown = rebuilt.truncate(widths[j], ellipsis).unwrap_or(rebuilt);
                    (runs, size) = (shown.parts, shown.width);
                }
                let missing = (widths[j] - size).max(0);
                let aligned_right = right_at.contains(&j);
                if aligned_right && missing != 0 {
                    parts.push(Run::plain(&spaces(missing)));
                    total += missing;
                }
                parts.extend(runs);
                total += size;
                if j < last {
                    if !aligned_right && missing != 0 {
                        parts.push(Run::plain(&spaces(missing)));
                        total += missing;
                    }
                    parts.push(Run::plain(&spaces(gap)));
                    total += gap;
                }
            }
        }
        lines.push(style.fit(&Text::joined(parts, total)));
    }
    lines
}

fn cell_text(cell: Option<&Cell>) -> Cow<'_, str> {
    match cell {
        Some(Cell::Str(value) | Cell::Run(value, _)) => Cow::Borrowed(value),
        Some(Cell::Text(text)) => Cow::Owned(text.plain()),
        Some(Cell::Empty) | None => Cow::Borrowed(""),
    }
}

/// A table as plain strings, for pipes: the same layout as [`table`] with no width to fit, built
/// without styled runs because nothing is coloured. It runs for every piped result, some tens of
/// thousands of lines long, so each line is written once, into one string.
fn plain_cells(rows: &[Vec<Cell>], options: &TableOptions<'_>) -> Vec<Text> {
    let header_row: Option<Vec<Cell>> = options
        .headers
        .map(|h| h.iter().map(|v| Cell::Str(v.clone())).collect());
    let mut table_rows: Vec<&Vec<Cell>> = Vec::with_capacity(rows.len() + 1);
    if let Some(header_row) = &header_row {
        table_rows.push(header_row);
    }
    table_rows.extend(rows.iter());
    let columns = table_rows.iter().map(|row| row.len()).max().unwrap_or(0);
    let texts: Vec<Vec<Cow<'_, str>>> = table_rows
        .iter()
        .map(|row| (0..columns).map(|i| cell_text(row.get(i))).collect())
        .collect();
    plain_table(&texts, options)
}

/// The lines of a table whose cells are the plain strings of `rows`, the headers first.
pub fn plain_table(rows: &[Vec<Cow<'_, str>>], options: &TableOptions<'_>) -> Vec<Text> {
    let TableOptions {
        indent,
        gap,
        right,
        cap,
        ..
    } = *options;
    let columns = rows.iter().map(Vec::len).max().unwrap_or(0);
    // The width of each column that has anything in it, in the order of the columns.
    let mut shown: Vec<(usize, i64, bool, bool)> = Vec::new();
    let mut lines_needing_one_line = vec![false; columns];
    for (index, need) in lines_needing_one_line.iter_mut().enumerate() {
        let mut any = false;
        let mut ascii = true;
        for row in rows {
            let value = row.get(index).map_or("", |v| v.as_ref());
            any |= !value.is_empty();
            ascii &= value.is_ascii();
            *need |= value.contains('\n');
        }
        if !any {
            continue;
        }
        let is_right = right.contains(&(index as i64));
        let sizes: Vec<i64> = rows
            .iter()
            .map(|row| {
                let value = row.get(index).map_or("", |v| v.as_ref());
                let value = if *need {
                    Cow::Owned(one_line(value))
                } else {
                    Cow::Borrowed(value)
                };
                if ascii {
                    value.len() as i64
                } else {
                    width_of(&value)
                }
            })
            .collect();
        shown.push((index, column_width(&sizes, cap, is_right), is_right, ascii));
    }
    if shown.is_empty() {
        return rows.iter().map(|_| Text::new()).collect();
    }
    let lead = spaces(indent);
    let space = spaces(gap);
    let mut lines = Vec::with_capacity(rows.len());
    for row in rows {
        let mut line = String::with_capacity(lead.len() + shown.len() * 16);
        line.push_str(&lead);
        for (at, &(index, width, is_right, ascii)) in shown.iter().enumerate() {
            if at > 0 {
                line.push_str(&space);
            }
            let raw = row.get(index).map_or("", |v| v.as_ref());
            let value = if lines_needing_one_line[index] {
                Cow::Owned(one_line(raw))
            } else {
                Cow::Borrowed(raw)
            };
            // As Python measured it: an ASCII column by its length, whatever its controls.
            let size = if ascii {
                value.len() as i64
            } else {
                width_of(&value)
            };
            let fill = (width - size).max(0) as usize;
            if is_right {
                line.extend(std::iter::repeat_n(' ', fill));
                line.push_str(&value);
            } else {
                line.push_str(&value);
                line.extend(std::iter::repeat_n(' ', fill));
            }
        }
        let kept = line.trim_end_matches(is_space).len();
        line.truncate(kept);
        lines.push(Text::owned_plain(line));
    }
    lines
}

/// Keys and values: keys dim and aligned, values wrapped under themselves on a terminal.
pub fn pairs(style: &Style, rows: &[(String, Cell)], indent: i64, width: Option<i64>) -> Vec<Text> {
    let shown: Vec<(&String, Text)> = rows
        .iter()
        .filter(|(_, v)| v.is_truthy())
        .map(|(k, v)| (k, text(v)))
        .collect();
    if shown.is_empty() {
        return Vec::new();
    }
    let key_width = match width {
        Some(width) if width != 0 => width,
        _ => shown.iter().map(|(k, _)| width_of(k)).max().unwrap_or(0),
    };
    let mut lines = Vec::new();
    for (key, value) in &shown {
        let lead = Text::of(&[
            Piece::Str(&spaces(indent)),
            Piece::Run(&pad(key, key_width), "dim"),
            Piece::Str("  "),
        ]);
        lines.extend(wrap(style, value, 0, indent + key_width + 2, Some(&lead)));
    }
    lines
}

/// One node of a tree: its label, the facts shown beside it, and its children (numbers of nodes
/// in the same list).
#[derive(Debug, Clone)]
pub struct Branch {
    pub label: Cell,
    pub facts: Vec<Cell>,
    pub children: Vec<usize>,
}

/// A tree with box-drawing connectors (ASCII ones in plain text), its facts aligned; the root is
/// the first of `nodes`.
pub fn tree(
    style: &Style,
    nodes: &[Branch],
    indent: i64,
    flex: Option<i64>,
    drop: &[i64],
) -> Vec<Text> {
    let root = &nodes[0];
    let mut rows: Vec<Vec<Cell>> = vec![[vec![root.label.clone()], root.facts.clone()].concat()];
    let (branch, last, pipe, blank) = (
        style.glyph_of("branch"),
        style.glyph_of("last"),
        style.glyph_of("pipe"),
        style.glyph_of("blank"),
    );
    let plain = style.width.is_none() && !style.colour;
    // Depth first with a stack rather than recursion, so a deep lineage cannot hit the limit.
    let count = root.children.len();
    let mut pending: Vec<(usize, String, bool)> = root
        .children
        .iter()
        .enumerate()
        .map(|(i, &child)| (child, String::new(), i == count - 1))
        .collect();
    pending.reverse();
    while let Some((node, prefix, is_last)) = pending.pop() {
        let node = &nodes[node];
        let connector = format!("{prefix}{}", if is_last { last } else { branch });
        let label = if plain {
            Cell::Str(format!("{connector}{}", plain_of(&node.label)))
        } else {
            let mut line = Text::of(&[Piece::Run(&connector, "dim")]);
            line.append(&Piece::Text(&text(&node.label)));
            Cell::Text(line)
        };
        rows.push([vec![label], node.facts.clone()].concat());
        let below = format!("{prefix}{}", if is_last { blank } else { pipe });
        let count = node.children.len();
        for (i, &child) in node.children.iter().enumerate().rev() {
            pending.push((child, below.clone(), i == count - 1));
        }
    }
    let options = TableOptions {
        indent,
        gap: 2,
        right: &[],
        flex,
        cap: Some(56),
        headers: None,
        drop,
    };
    table(style, &rows, &options)
}

/// A coverage bar, drawn only on a colour terminal where it reads at a glance.
pub fn bar(style: &Style, share: f64, width: i64) -> Text {
    if !(style.colour && style.unicode) {
        return Text::new();
    }
    // Python's `max(0.0, min(share, 1.0))`, which leaves a number that is not one as 0.
    let low = if share < 1.0 || share.is_nan() {
        share
    } else {
        1.0
    };
    let clamped = if low > 0.0 { low } else { 0.0 };
    let filled = (clamped * width as f64).round_ties_even() as i64;
    let role_name = if share >= 0.9 {
        "ok"
    } else if share >= 0.6 {
        "warn"
    } else {
        "error"
    };
    let mut line = Text::new();
    line.push(
        &style.glyph_of("bar").repeat(filled.max(0) as usize),
        role_name,
    );
    line.push(
        &style
            .glyph_of("bar_empty")
            .repeat((width - filled).max(0) as usize),
        "dim",
    );
    line
}

/// A shell command to copy. Plain, it is one line. On a terminal too narrow for it, it breaks
/// between words with a trailing backslash, so it still runs when pasted and no word is split
/// across lines.
pub fn command(style: &Style, value: &str, indent: i64) -> Vec<Text> {
    let whole = |mut line: Text| {
        line.whole = true;
        line
    };
    let fits = style
        .width
        .is_none_or(|width| indent + width_of(value) <= width);
    if fits {
        return vec![whole(Text::of(&[
            Piece::Str(&spaces(indent)),
            Piece::Str(value),
        ]))];
    }
    let width = style.width.expect("a width");
    let mut lines = Vec::new();
    let mut current = spaces(indent);
    let room = width - width_of(style.glyph_of("continue"));
    for word in value.split(' ') {
        if !strip(&current).is_empty() && width_of(&current) + 1 + width_of(word) > room {
            lines.push(whole(Text::of(&[
                Piece::Str(&current),
                Piece::Run(style.glyph_of("continue"), "dim"),
            ])));
            current = format!("{}{word}", spaces(indent + 4));
        } else {
            if !strip(&current).is_empty() {
                current.push(' ');
            }
            current.push_str(word);
        }
    }
    lines.push(whole(Text::of(&[Piece::Str(&current)])));
    lines
}

// SQL

const KEYWORDS: &[&str] = &[
    "ALL",
    "AND",
    "ANY",
    "AS",
    "ASC",
    "BETWEEN",
    "BY",
    "CASE",
    "CAST",
    "CROSS",
    "CURRENT",
    "DESC",
    "DISTINCT",
    "ELSE",
    "END",
    "EXCEPT",
    "EXISTS",
    "FALSE",
    "FILTER",
    "FOLLOWING",
    "FROM",
    "FULL",
    "GROUP",
    "HAVING",
    "IF",
    "ILIKE",
    "IN",
    "INNER",
    "INTERSECT",
    "INTERVAL",
    "IS",
    "JOIN",
    "LATERAL",
    "LEFT",
    "LIKE",
    "LIMIT",
    "NOT",
    "NULL",
    "NULLS",
    "ON",
    "OR",
    "ORDER",
    "OUTER",
    "OVER",
    "PARTITION",
    "PRECEDING",
    "QUALIFY",
    "RANGE",
    "RIGHT",
    "ROW",
    "ROWS",
    "SELECT",
    "THEN",
    "TRUE",
    "UNBOUNDED",
    "UNION",
    "USING",
    "WHEN",
    "WHERE",
    "WINDOW",
    "WITH",
    "WITHIN",
];

fn token_pattern() -> &'static Regex {
    static TOKEN: OnceLock<Regex> = OnceLock::new();
    TOKEN.get_or_init(|| {
        Regex::new(concat!(
            r"(?s)(?P<string>'(?:[^']|'')*'?)",
            r#"|(?P<quoted>"(?:[^"]|"")*"?|`[^`]*`?)"#,
            r#"|(?P<name>[A-Za-z_][A-Za-z0-9_$]*(?:\.(?:[A-Za-z_][A-Za-z0-9_$]*|"[^"]*"|\*))*)"#,
            r"|(?P<number>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+)",
            r#"|(?P<other>[^'"`A-Za-z_0-9.]+|.)"#,
        ))
        .expect("a valid expression")
    })
}

/// `isupper()` of an ASCII token: some cased character, and none of them lower case.
fn is_upper(token: &str) -> bool {
    token.bytes().any(|b| b.is_ascii_uppercase()) && !token.bytes().any(|b| b.is_ascii_lowercase())
}

/// SQL with light highlighting: keywords and functions, and literals. Identifiers stay plain, as
/// do words in lower case, so a column called `date` is not taken for a keyword. The text is
/// already put in words where a relation is labelled with a reading.
pub fn sql(value: &str) -> Text {
    let pattern = token_pattern();
    let mut runs: Vec<Run> = Vec::new();
    let mut pieces = String::new();
    let mut current = "";
    for found in pattern.captures_iter(value) {
        let whole = found.get(0).expect("a match");
        let token = whole.as_str();
        let mut role_name = "";
        if found.name("string").is_some() || found.name("number").is_some() {
            role_name = "literal";
        } else if found.name("name").is_some()
            && is_upper(token)
            && !token.contains('.')
            && (KEYWORDS.contains(&token) || value[whole.end()..].starts_with('('))
        {
            role_name = if matches!(token, "TRUE" | "FALSE" | "NULL") {
                "literal"
            } else {
                "keyword"
            };
        }
        if role_name != current && !pieces.is_empty() {
            runs.push(Run::new(&pieces, current));
            pieces.clear();
        }
        current = role_name;
        pieces.push_str(token);
    }
    if !pieces.is_empty() {
        runs.push(Run::new(&pieces, current));
    }
    let mut line = Text::new();
    for run in &runs {
        line.push(&run.value, &run.role);
    }
    line
}

/// `= <sql>`, highlighted, wrapped under itself on a terminal.
pub fn formula(style: &Style, value: &Text, indent: i64, lead: &str) -> Vec<Text> {
    let first = Text::of(&[Piece::Str(&spaces(indent)), Piece::Run(lead, "dim")]);
    wrap(
        style,
        value,
        0,
        indent + keys::length(lead) as i64,
        Some(&first),
    )
}

#[cfg(test)]
mod tests;

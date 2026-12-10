//! Redefining a business term across the tools that implement it: where its definition sits in
//! each file, the text edits that change it, and the certificate that says what was proved.
//!
//! Python gathers what the readers know (the columns, their formulas and the files) and asks the
//! identity test whether two formulas are the same. Everything else is here: the sites in a file
//! that hold a condition or an expression ([`sql`], [`pystr`], [`lookml`]), the classification
//! of what a build found ([`find`]), the edits applied byte for byte with a unified diff
//! ([`plan`]), and the verdict and its text ([`certificate`]).
//!
//! Nothing here evaluates or runs the text it reads: a file is cut into tokens and the spans of
//! the parts that matter are reported, and a part that cannot be replaced exactly (it holds
//! Jinja, an escape or a reference this module does not resolve) is reported as it is.

pub mod certificate;
pub mod dax;
pub mod find;
pub mod lookml;
pub mod plan;
pub mod pystr;
#[cfg(feature = "python")]
pub mod python;
pub mod sql;

/// What a [`Site`] holds.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum SiteKind {
    /// One condition of a `WHERE` clause or a `CASE WHEN`, a term of an `AND`.
    Conjunct,
    /// The expression of a `SELECT` item that has an `AS` name.
    Item,
    /// Text the reader cannot cut exactly, because dialects read it differently (a backslash
    /// before a closing quote, a `#` comment, a dollar-quoted string). The file is not rewritten.
    Unsafe,
}

/// A relation a select reads: the name it is written with and the alias it is given, as the file
/// writes them (quotes and case included). A subquery or a macro has an alias and no name.
#[derive(Clone, Debug, Default)]
pub struct Binder {
    pub alias: Option<String>,
    pub relation: Option<String>,
}

/// A part of a file that a definition can be changed at.
#[derive(Clone, Debug)]
pub struct Site {
    pub kind: SiteKind,
    /// `where`, `when` or `select`.
    pub clause: &'static str,
    /// The conditions of one clause share a group, which is numbered from 1; an item has none.
    pub group: usize,
    /// The `SELECT` the site belongs to, numbered from 0 in a text: a condition and the item it
    /// guards are in one select.
    pub select: usize,
    /// Whether that select reads from anything but one named relation (a `JOIN` of any kind, a comma, an
    /// `APPLY`, a Jinja statement in its `FROM`, any other text after the table), so that a bare column may belong to either.
    pub joined: bool,
    /// Whether that select's `FROM` holds a Jinja statement, which may add tables.
    pub from_jinja: bool,
    /// The relations its own `FROM` reads, as written.
    pub binders: Vec<Binder>,
    /// Byte offsets into the text read, `start..end`.
    pub start: usize,
    pub end: usize,
    /// The line, from 1, that `start` is on.
    pub line: usize,
    pub text: String,
    /// Whether the text holds Jinja, which a rewrite does not read.
    pub jinja: bool,
    /// For an item, its `AS` name, in lower case.
    pub alias: Option<String>,
    /// Where the text sits in a larger one: the measure of a LookML file as `view.measure`.
    pub scope: Option<String>,
}

impl Site {
    /// The site as JSON, for Python.
    pub fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "kind": match self.kind {
                SiteKind::Conjunct => "conjunct",
                SiteKind::Item => "item",
                SiteKind::Unsafe => "unsafe",
            },
            "clause": self.clause,
            "group": self.group,
            "select": self.select,
            "joined": self.joined,
            "from_jinja": self.from_jinja,
            "binders": self.binders.iter().map(|b| serde_json::json!({"alias": b.alias, "relation": b.relation})).collect::<Vec<_>>(),
            "start": self.start,
            "end": self.end,
            "line": self.line,
            "text": self.text,
            "jinja": self.jinja,
            "alias": self.alias,
            "scope": self.scope,
        })
    }

    /// The site as if its text started at `offset` bytes and `line - 1` lines into a file, and its
    /// selects were numbered after `selects` others.
    pub(crate) fn shifted(mut self, offset: usize, lines: usize, selects: usize) -> Self {
        self.select += selects;
        self.start += offset;
        self.end += offset;
        self.line += lines;
        self
    }
}

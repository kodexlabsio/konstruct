//! The edits that make the SQL of a file read a changed table in its new shape and give what it
//! gave before.
//!
//! The text is cut into tokens (the reader of [`crate::redefine::sql`]), the `SELECT`s are found
//! with what each reads from, and every reference to a changed column is resolved through the
//! aliases of its scope and of the scopes around it, with the columns of the tables the caller
//! knows deciding a bare name. A reference is then replaced by what stands for the old column in
//! the new shape, and where it is the whole of a select item it keeps the name it had, so that the
//! relation the file builds has the columns it had. `SELECT *` over a changed table is written out.
//!
//! Anything the reader cannot place exactly is refused for its statement, with the reason, and the
//! statement is left as it was: a bare name that two tables could own, `USING (column)`, a `*` with
//! a modifier, `COLUMNS(...)`, a Jinja expression that names the column, and text that dialects
//! read differently. The edits are spans of the text given, so everything else in the file stays
//! as it was written.

use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Value, json};

use super::grammar::{Expr, Literal};
use crate::redefine::sql::{CLAUSE, Kind, Scan, nesting};

/// How one column changed.
/// The types a quotient is written through: the dividend is cast to `wide`, and the result to
/// `back`, the type of the column it replaces.
#[derive(Clone, Debug)]
pub struct Cast {
    pub wide: Option<String>,
    pub back: Option<String>,
}

#[derive(Clone, Debug)]
pub enum How {
    Rename {
        to: String,
        /// Written with its capitals kept, in double quotes.
        quoted: bool,
        /// The new name as the dialect writes it when it must not be read as a keyword or a
        /// function (`"user"`, `` `user` ``), when the caller found it so.
        written: Option<String>,
    },
    Replace {
        expr: Expr,
        /// How a division is written where the dialect's `/` truncates two integers or keeps the
        /// scale of its operands.
        cast: Option<Cast>,
    },
    Move {
        target: Vec<String>,
        target_column: String,
        via: String,
        target_via: String,
    },
    Recode {
        from: Literal,
        to: Literal,
    },
}

/// A change to one column of a table, whose key is `table` (lower case).
#[derive(Clone, Debug)]
pub struct Change {
    pub table: Vec<String>,
    pub column: String,
    pub how: How,
}

/// A table the caller knows: its key (lower case) and the columns it has, in order, in the old shape.
#[derive(Clone, Debug)]
pub struct Table {
    pub parts: Vec<String>,
    pub columns: Vec<String>,
    /// Whether `columns` is every column the table has, in its order, as the warehouse or its
    /// declaration gives them. A `*` is written out only from such a list.
    pub exact: bool,
    /// Each column as the dialect writes it in exact case, quoted (`"user"`, `"CustomerName"`), in
    /// the order of `columns`; a `*` is written out with these, so that a reserved word or a name
    /// with capitals reads as the column it is. Empty: the names as they are.
    pub written: Vec<String>,
    /// The Jinja calls dbt resolves to this table, as `ref:name` and `source:source.name`, lower
    /// case. A call that is not listed here is not this table, whatever its last part is.
    pub calls: Vec<String>,
}

/// A replacement of the bytes `start..end` of the text with `new`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Edit {
    pub start: usize,
    pub end: usize,
    pub new: String,
    pub statement: usize,
}

/// One statement of the file and what was found in it.
#[derive(Clone, Debug)]
pub struct Statement {
    pub index: usize,
    pub start: usize,
    pub end: usize,
    /// References to a changed column and stars over a changed table.
    pub hits: usize,
    pub refusal: Option<String>,
    /// Whether an edit of it lies inside a Jinja block (`{% if %}`, `{% for %}`), which a render
    /// that takes one branch does not show.
    pub branch: bool,
}

#[derive(Clone, Debug, Default)]
pub struct Output {
    pub statements: Vec<Statement>,
    pub edits: Vec<Edit>,
}

impl Output {
    pub fn to_json(&self, text: &str) -> Value {
        json!({
            "statements": self.statements.iter().map(|s| json!({
                "index": s.index, "start": s.start, "end": s.end, "hits": s.hits,
                "refusal": s.refusal, "branch": s.branch,
            })).collect::<Vec<_>>(),
            "edits": self.edits.iter().map(|e| json!({
                "start": e.start, "end": e.end, "old": text[e.start..e.end],
                "new": e.new, "statement": e.statement,
            })).collect::<Vec<_>>(),
        })
    }
}

/// The deepest nesting of brackets a text may have.
const MAX_NESTING: usize = 512;

/// The most relations one `FROM` may list: what a bare name belongs to is found by looking at each.
const MAX_BINDERS: usize = 256;

fn unquote(written: &str) -> String {
    written
        .trim_matches(|c| c == '"' || c == '`')
        .to_ascii_lowercase()
}

/// Whether the name `written` (its parts, lower case) can be the table `key`: the last parts agree.
fn names(written: &[String], key: &[String]) -> bool {
    let n = written.len().min(key.len());
    n > 0 && written[written.len() - n..] == key[key.len() - n..]
}

/// The relation a Jinja call names, as parts: `ref('x')` is `x`, `source('s', 't')` is `s.t`.
fn call_parts(call: &str) -> Option<(&'static str, Vec<String>)> {
    let inner = call
        .strip_prefix("{{")?
        .strip_suffix("}}")?
        .trim_matches(|c: char| c.is_whitespace() || c == '-' || c == '+');
    let (function, rest) = if let Some(r) = inner.strip_prefix("ref") {
        ("ref", r)
    } else {
        ("source", inner.strip_prefix("source")?)
    };
    let args = rest
        .trim_start()
        .strip_prefix('(')?
        .trim_end()
        .strip_suffix(')')?;
    let words: Vec<String> = args
        .split(',')
        .map(|a| {
            a.trim()
                .trim_matches(|c| c == '\'' || c == '"')
                .to_ascii_lowercase()
        })
        .collect();
    if words.iter().any(|w| w.is_empty()) {
        return None;
    }
    let parts = if function == "ref" {
        vec![words.last()?.clone()]
    } else {
        words
    };
    Some((function, parts))
}

/// The name a table is looked up by: for a dbt call, the call itself (`ref:orders`), whose last
/// part would otherwise match any table of that name; else the parts, matched by their ends.
fn is_table(call: Option<&str>, parts: &[String], table: &[String], calls: &[String]) -> bool {
    match call {
        Some(call) => calls.iter().any(|c| c == call),
        None => names(parts, table),
    }
}

#[derive(Clone, Debug)]
struct Binder {
    /// The relation, as parts in lower case; empty for a subquery or a table function.
    parts: Vec<String>,
    alias: Option<String>,
    /// The alias as written, or the last part of the name as written.
    qualifier: String,
    /// The name as written, for a Jinja call the call itself.
    written: String,
    jinja: bool,
    /// The columns, when they are known.
    columns: Option<Vec<String>>,
    /// Whether they are all of them, in order.
    exact: bool,
    /// The columns as they are written when a `*` is expanded, in the order of `columns`.
    written_columns: Vec<String>,
    /// The index in `Reader::groups` when this is a changed table.
    changed: Option<usize>,
    /// The token after the relation and its alias, and after its `ON` or `USING` as well.
    cond_end: usize,
}

struct Select {
    tok: usize,
    /// The `FROM` that starts the relations the select reads.
    from: Option<usize>,
    binders: Vec<Binder>,
    /// The select list: each item's tokens, and where its alias is.
    list: Vec<Item>,
    parent: Option<usize>,
}

#[derive(Clone, Debug)]
struct Item {
    from: usize,
    to: usize,
    /// The tokens of the expression, without an alias.
    expr_to: usize,
    alias: Option<usize>,
}

struct Group {
    table: Vec<String>,
    columns: Vec<String>,
    exact: bool,
    written: Vec<String>,
    calls: Vec<String>,
    changes: Vec<Change>,
}

impl Group {
    fn change(&self, column: &str) -> Option<&Change> {
        self.changes
            .iter()
            .find(|c| c.column.eq_ignore_ascii_case(column))
    }
}

const NOT_BEFORE_ALIAS: [&str; 24] = [
    "and", "or", "not", "in", "is", "like", "ilike", "between", "then", "else", "when", "case",
    "distinct", "on", "as", "by", "select", "interval", "from", "where", "using", "over", "filter",
    "all",
];

const JOIN_START: [&str; 8] = [
    "join",
    "inner",
    "left",
    "right",
    "full",
    "cross",
    "natural",
    "straight_join",
];

struct Run {
    /// Token indexes of the names of the run, without the dots.
    names: Vec<usize>,
    first: usize,
    last: usize,
}

struct Reader<'a> {
    scan: Scan<'a>,
    text: &'a str,
    selects: Vec<Select>,
    groups: Vec<Group>,
    catalog: &'a [Table],
    ctes: BTreeSet<String>,
    refusals: BTreeMap<usize, String>,
    stmt_of: Vec<usize>,
    edits: Vec<Edit>,
    hits: BTreeMap<usize, usize>,
    /// The joins to add: (select, binder, group, change index) to the alias.
    joins: BTreeMap<(usize, usize, String), String>,
    taken: BTreeSet<String>,
    /// The aliases of each select's items, and the names it reads bare, in lower case.
    aliases: BTreeMap<usize, BTreeSet<String>>,
    bare: BTreeMap<usize, BTreeSet<String>>,
    /// Whether each statement has a select that reads a changed table.
    reading: Vec<bool>,
}

enum Resolved {
    Hit { select: usize, binder: usize },
    Not,
    Refuse(String),
}

impl<'a> Reader<'a> {
    fn tok(&self, i: usize) -> &str {
        &self.text[self.scan.toks[i].start..self.scan.toks[i].end]
    }

    fn is_jinja(&self, i: usize) -> bool {
        self.scan.toks.get(i).is_some_and(|t| t.kind == Kind::Jinja)
    }

    fn name_text(&self, i: usize) -> String {
        unquote(self.tok(i))
    }

    fn stops(&self, k: usize) -> bool {
        k >= self.scan.toks.len()
            || self.scan.punct(k, b')')
            || self.scan.punct(k, b';')
            || CLAUSE.iter().any(|w| self.scan.word(k, w))
    }

    fn known(
        &self,
        call: Option<&str>,
        parts: &[String],
    ) -> Option<(Vec<String>, bool, Vec<String>)> {
        let found: Vec<&Table> = self
            .catalog
            .iter()
            .filter(|t| is_table(call, parts, &t.parts, &t.calls))
            .collect();
        (found.len() == 1).then(|| {
            (
                found[0].columns.clone(),
                found[0].exact,
                found[0].written.clone(),
            )
        })
    }

    fn binder(&self, k: usize, next: usize, alias: Option<String>, after: usize) -> Binder {
        let jinja = self.is_jinja(k);
        let call: Option<String> = if jinja {
            call_parts(self.tok(k)).map(|(f, p)| format!("{f}:{}", p.join(".")))
        } else {
            None
        };
        let (parts, written): (Vec<String>, String) = if jinja {
            let call = self.tok(k);
            (
                call_parts(call).map(|c| c.1).unwrap_or_default(),
                call.to_string(),
            )
        } else if self.scan.punct(k, b'(') {
            (Vec::new(), String::new())
        } else {
            (
                (k..next)
                    .filter(|&i| self.scan.is_name(i))
                    .map(|i| self.name_text(i))
                    .collect(),
                self.scan.written(k, next - 1),
            )
        };
        let cte = parts.len() == 1 && self.ctes.contains(&parts[0]);
        let parts = if cte { Vec::new() } else { parts };
        let last = (k..next)
            .rfind(|&i| self.scan.is_name(i))
            .map(|i| self.tok(i).to_string())
            .or_else(|| parts.last().cloned())
            .unwrap_or_default();
        let qualifier = alias
            .clone()
            .or_else(|| (!written.is_empty() && !jinja).then(|| last.clone()))
            .or_else(|| parts.last().cloned())
            .unwrap_or_default();
        let changed = (!parts.is_empty())
            .then(|| {
                self.groups
                    .iter()
                    .position(|g| is_table(call.as_deref(), &parts, &g.table, &g.calls))
            })
            .flatten();
        let (columns, exact, written_columns) = match changed {
            Some(g) => (
                Some(self.groups[g].columns.clone()),
                self.groups[g].exact,
                self.groups[g].written.clone(),
            ),
            None if parts.is_empty() => (None, false, Vec::new()),
            None => match self.known(call.as_deref(), &parts) {
                Some((columns, exact, written)) => (Some(columns), exact, written),
                None => (None, false, Vec::new()),
            },
        };
        Binder {
            parts,
            alias: alias.map(|a| unquote(&a)),
            qualifier,
            written,
            jinja,
            columns,
            exact,
            written_columns,
            changed,
            cond_end: after,
        }
    }

    fn select_from(&self, at: usize) -> Option<usize> {
        let end = self.scan.toks.len();
        for j in self.scan.own(at + 1, end) {
            if self.scan.depth[j] < self.scan.depth[at]
                || self.scan.punct(j, b')')
                || self.scan.punct(j, b';')
                || self.scan.word(j, "select")
                || self.scan.word(j, "union")
                || self.scan.word(j, "except")
                || self.scan.word(j, "intersect")
            {
                return None;
            }
            if self.scan.word(j, "from") && !(j > 0 && self.scan.word(j - 1, "distinct")) {
                return Some(j);
            }
        }
        None
    }

    fn binders_of(&self, from: usize) -> Vec<Binder> {
        let mut out = Vec::new();
        let (mut k, mut want) = (from + 1, true);
        while !self.stops(k) && !self.scan.word(k, "select") {
            if want {
                want = false;
                if let Some((next, _)) = self.scan.relation(k) {
                    let (after_alias, alias) = self.scan.alias(next);
                    let mut m = after_alias;
                    while !self.stops(m) && !self.join_start(m) {
                        m = if self.scan.punct(m, b'(') || self.scan.punct(m, b'[') {
                            self.scan.close[m] + 1
                        } else {
                            m + 1
                        };
                    }
                    let m = m.min(self.scan.toks.len());
                    out.push(self.binder(k, next, alias, m));
                    k = m;
                    continue;
                }
            }
            if self.scan.word(k, "join") || self.scan.punct(k, b',') {
                want = true;
                k += 1;
            } else if self.scan.punct(k, b'(') || self.scan.punct(k, b'[') {
                k = self.scan.close[k] + 1;
            } else {
                k += 1;
            }
        }
        out
    }

    fn join_start(&self, m: usize) -> bool {
        self.scan.punct(m, b',')
            || self.scan.word(m, "join")
            || (JOIN_START.iter().any(|w| self.scan.word(m, w)) && !self.scan.punct(m + 1, b'('))
    }

    fn list_items(&self, select: usize, from: Option<usize>) -> Vec<Item> {
        let toks = &self.scan.toks;
        let mut first = select + 1;
        if self.scan.word(first, "distinct") || self.scan.word(first, "all") {
            first += 1;
        }
        let end = from.unwrap_or_else(|| {
            self.scan
                .own(first, toks.len())
                .find(|&j| self.stops(j))
                .unwrap_or(toks.len())
        });
        let mut items = Vec::new();
        let mut start = first;
        let mut cuts: Vec<usize> = self
            .scan
            .own(first, end)
            .filter(|&j| self.scan.punct(j, b','))
            .collect();
        cuts.push(end);
        for cut in cuts {
            if cut > start {
                items.push(self.item(start, cut));
            }
            start = cut + 1;
        }
        items
    }

    fn item(&self, from: usize, to: usize) -> Item {
        if to - from >= 3 && self.scan.word(to - 2, "as") && self.scan.is_name(to - 1) {
            return Item {
                from,
                to,
                expr_to: to - 2,
                alias: Some(to - 1),
            };
        }
        let last = self.tok(to - 1).to_ascii_lowercase();
        if to - from >= 2
            && self.scan.is_name(to - 1)
            && !["end", "null", "true", "false"].contains(&last.as_str())
        {
            let before = to - 2;
            let t = self.scan.toks[before];
            let ends = matches!(t.kind, Kind::Word | Kind::Quoted | Kind::Str)
                || self.scan.punct(before, b')')
                || self.scan.punct(before, b']');
            let keyword = t.kind == Kind::Word
                && NOT_BEFORE_ALIAS
                    .iter()
                    .any(|w| self.tok(before).eq_ignore_ascii_case(w));
            if ends && !keyword && !self.scan.punct(before, b'.') {
                return Item {
                    from,
                    to,
                    expr_to: to - 1,
                    alias: Some(to - 1),
                };
            }
        }
        Item {
            from,
            to,
            expr_to: to,
            alias: None,
        }
    }

    /// Whether a run of names is a read of a column (or of a name that may be one), not a call, an
    /// alias, or the name of a named argument (`name := value`, `name => value`).
    fn is_reference(&self, run: &Run) -> bool {
        let after = run.last + 1;
        !(self.scan.punct(after, b'(')
            || (run.first > 0 && self.scan.word(run.first - 1, "as"))
            || (self.scan.punct(after, b':') && self.scan.punct(after + 1, b'='))
            || (self.scan.punct(after, b'=') && self.scan.punct(after + 1, b'>')))
    }

    /// The run of names at token `i`, when one starts there.
    fn run(&self, i: usize) -> Option<Run> {
        if !self.scan.is_name(i) || (i > 0 && self.scan.punct(i - 1, b'.')) {
            return None;
        }
        // A name written against a single colon is a field of a semi-structured value
        // (`payload:amount`) or a bound parameter (`:amount`), never a column. Behind a string
        // (`{'k':amount}`) it is the value of a struct's field; `::` is a cast.
        if i > 0
            && self.scan.punct(i - 1, b':')
            && !(i > 1 && self.scan.punct(i - 2, b':'))
            && self.scan.toks[i - 1].end == self.scan.toks[i].start
            && !(i > 1 && self.scan.toks[i - 2].kind == Kind::Str)
        {
            return None;
        }
        let mut names = vec![i];
        let mut last = i;
        while self.scan.punct(last + 1, b'.') && self.scan.is_name(last + 2) {
            last += 2;
            names.push(last);
        }
        Some(Run {
            names,
            first: i,
            last,
        })
    }

    fn qualifier_matches(&self, binder: &Binder, qualifier: &[String]) -> bool {
        if qualifier.len() == 1 {
            return match &binder.alias {
                Some(a) => *a == qualifier[0],
                None => binder.parts.last().is_some_and(|p| *p == qualifier[0]),
            };
        }
        binder.alias.is_none() && !binder.parts.is_empty() && names(qualifier, &binder.parts)
    }

    fn resolve(&self, select: usize, run: &Run) -> Resolved {
        let column = self.name_text(run.last);
        if self.selects[select].binders.len() > MAX_BINDERS {
            return Resolved::Refuse(format!(
                "{column} is read in a SELECT whose FROM lists more than {MAX_BINDERS} relations"
            ));
        }
        let qualifier: Vec<String> = run.names[..run.names.len() - 1]
            .iter()
            .map(|&i| self.name_text(i))
            .collect();
        let mut at = Some(select);
        while let Some(s) = at {
            let sel = &self.selects[s];
            if !qualifier.is_empty() {
                if let Some(b) = sel
                    .binders
                    .iter()
                    .position(|b| self.qualifier_matches(b, &qualifier))
                {
                    let ours = sel.binders[b]
                        .changed
                        .is_some_and(|g| self.groups[g].change(&column).is_some());
                    return if ours {
                        Resolved::Hit {
                            select: s,
                            binder: b,
                        }
                    } else {
                        Resolved::Not
                    };
                }
            } else if !sel.binders.is_empty() {
                let mut owners = Vec::new();
                let mut unknown = 0;
                for (b, binder) in sel.binders.iter().enumerate() {
                    match &binder.columns {
                        Some(cols) if cols.iter().any(|c| c.eq_ignore_ascii_case(&column)) => {
                            owners.push(b);
                        }
                        Some(_) => {}
                        None => unknown += 1,
                    }
                }
                let ours: Vec<usize> = owners
                    .iter()
                    .copied()
                    .filter(|&b| {
                        sel.binders[b]
                            .changed
                            .is_some_and(|g| self.groups[g].change(&column).is_some())
                    })
                    .collect();
                if let Some(&b) = ours.first() {
                    if owners.len() > 1 || unknown > 0 {
                        return Resolved::Refuse(format!(
                            "{column} is read without a table, and more than one table in its SELECT may hold it"
                        ));
                    }
                    return Resolved::Hit {
                        select: s,
                        binder: b,
                    };
                }
                if !owners.is_empty() || unknown > 0 {
                    return Resolved::Not;
                }
            }
            at = sel.parent;
        }
        Resolved::Not
    }

    fn fresh_alias(&mut self, base: &str) -> String {
        let mut name = format!("heal_{base}");
        let mut n = 1;
        while self.taken.contains(&name) {
            n += 1;
            name = format!("heal_{base}_{n}");
        }
        self.taken.insert(name.clone());
        name
    }

    fn refuse(&mut self, statement: usize, why: String) {
        self.refusals.entry(statement).or_insert(why);
    }

    /// The alias of the join that brings a moved column to `binder`, adding the join once.
    fn join_alias(
        &mut self,
        select: usize,
        binder: usize,
        column: &str,
        target: &[String],
    ) -> String {
        let key = (select, binder, column.to_ascii_lowercase());
        if let Some(a) = self.joins.get(&key) {
            return a.clone();
        }
        let alias = self.fresh_alias(target.last().map_or("moved", String::as_str));
        self.joins.insert(key, alias.clone());
        alias
    }

    /// The qualifier text a reference to the changed table is written with in `binder`.
    fn prefix(&self, select: usize, binder: usize, qualified: bool) -> String {
        if !qualified {
            return String::new();
        }
        format!("{}.", self.selects[select].binders[binder].qualifier)
    }

    /// What stands for the old column `change.column` in the new shape. `prefix` qualifies the
    /// table's own columns; `alias` is the join that brought a moved column.
    fn stand_in(
        &self,
        change: &Change,
        reference: &str,
        prefix: &str,
        alias: &str,
        whole: bool,
    ) -> String {
        match &change.how {
            How::Rename {
                to,
                quoted,
                written,
            } => {
                if let Some(written) = written {
                    format!("{prefix}{written}")
                } else if *quoted {
                    format!("{prefix}\"{to}\"")
                } else {
                    format!("{prefix}{to}")
                }
            }
            How::Replace { expr, cast } => {
                let name = |c: &str| format!("{prefix}{c}");
                match cast {
                    Some(Cast {
                        wide,
                        back: Some(back),
                    }) if expr.divides() => {
                        format!(
                            "CAST({} AS {back})",
                            expr.sql(&name, false, wide.as_deref())
                        )
                    }
                    Some(cast) => expr.sql(&name, !whole, cast.wide.as_deref()),
                    None => expr.sql(&name, !whole, None),
                }
            }
            How::Move { target_column, .. } => format!("{alias}.{target_column}"),
            How::Recode { from, to } => format!(
                "CASE WHEN {reference} = {} THEN {} ELSE {reference} END",
                to.sql(),
                from.sql()
            ),
        }
    }

    fn literal_is(&self, i: usize, literal: &Literal) -> bool {
        let Some(t) = self.scan.toks.get(i) else {
            return false;
        };
        match literal {
            Literal::Text(s) => {
                t.kind == Kind::Str && self.tok(i) == format!("'{}'", s.replace('\'', "''"))
            }
            Literal::Number(n) => t.kind == Kind::Word && self.tok(i) == n,
        }
    }

    /// Whether the literal at `l` is part of a larger expression (`'x' || 'a'`, `'a' COLLATE c`,
    /// `'a'::text`), not the whole of one side of a comparison. `right` says it follows the column.
    fn tight(&self, l: usize, right: bool) -> bool {
        let operator = |i: usize| b"|+-*/%:.[(^&".iter().any(|&c| self.scan.punct(i, c));
        if right {
            operator(l + 1) || self.scan.word(l + 1, "collate")
        } else {
            l > 0 && (operator(l - 1) || self.scan.word(l - 1, "collate"))
        }
    }

    fn is_literal(&self, i: usize) -> bool {
        self.scan.toks.get(i).is_some_and(|t| {
            t.kind == Kind::Str
                || (t.kind == Kind::Word && self.tok(i).bytes().all(|b| b.is_ascii_digit()))
        })
    }

    /// For a recoded column, makes the edit a comparison with a literal calls for and gives
    /// `Some`, or gives `None` when the reference is to be replaced as a whole.
    fn recode_pattern(
        &mut self,
        run: &Run,
        statement: usize,
        from: &Literal,
        to: &Literal,
    ) -> Option<()> {
        let toks = self.scan.toks.len();
        let (first, last) = (run.first, run.last);
        // `IS [NOT] NULL` reads no value.
        if self.scan.word(last + 1, "is")
            && (self.scan.word(last + 2, "null")
                || (self.scan.word(last + 2, "not") && self.scan.word(last + 3, "null")))
        {
            return Some(());
        }
        let compare_after = |s: &Self, p: usize| -> Option<usize> {
            if s.scan.punct(p, b'=') {
                Some(p + 1)
            } else if (s.scan.punct(p, b'!') && s.scan.punct(p + 1, b'='))
                || (s.scan.punct(p, b'<') && s.scan.punct(p + 1, b'>'))
            {
                Some(p + 2)
            } else {
                None
            }
        };
        let mut literal_at = compare_after(self, last + 1);
        if literal_at.is_none() {
            // `'a' = column`
            let b = first;
            if b >= 2 && self.scan.punct(b - 1, b'=') && self.is_literal(b - 2) {
                literal_at = Some(b - 2);
            } else if b >= 3
                && ((self.scan.punct(b - 2, b'!') && self.scan.punct(b - 1, b'='))
                    || (self.scan.punct(b - 2, b'<') && self.scan.punct(b - 1, b'>')))
                && self.is_literal(b - 3)
            {
                literal_at = Some(b - 3);
            }
        }
        if let Some(l) = literal_at.filter(|&l| l < toks && self.is_literal(l)) {
            if self.tight(l, l > last) {
                return None;
            }
            if self.literal_is(l, from) {
                self.replace_token(l, &to.sql(), statement);
                return Some(());
            }
            if !self.literal_is(l, to) {
                return Some(());
            }
            return None;
        }
        // `column [NOT] IN ('a', 'b')`
        let mut p = last + 1;
        if self.scan.word(p, "not") {
            p += 1;
        }
        if self.scan.word(p, "in") && self.scan.punct(p + 1, b'(') {
            let open = p + 1;
            let close = self.scan.close[open];
            let inner: Vec<usize> = ((open + 1)..close).collect();
            let literals: Vec<usize> = inner
                .iter()
                .copied()
                .filter(|&i| !self.scan.punct(i, b','))
                .collect();
            let commas = inner.len() - literals.len();
            if literals.iter().all(|&i| self.is_literal(i))
                && commas + 1 == literals.len().max(1)
                && !literals.iter().any(|&i| self.literal_is(i, to))
            {
                for i in literals {
                    if self.literal_is(i, from) {
                        self.replace_token(i, &to.sql(), statement);
                    }
                }
                return Some(());
            }
        }
        None
    }

    fn replace_token(&mut self, i: usize, new: &str, statement: usize) {
        let t = self.scan.toks[i];
        self.edits.push(Edit {
            start: t.start,
            end: t.end,
            new: new.to_string(),
            statement,
        });
    }

    /// Whether a name the new shape reads is also an alias of the SELECT `owner`, where a bare name
    /// may mean the alias: the reference is then written with its table.
    fn collides(&self, owner: usize, how: &How) -> bool {
        let Some(aliases) = self.aliases.get(&owner) else {
            return false;
        };
        match how {
            How::Rename { to, .. } => aliases.contains(&to.to_ascii_lowercase()),
            How::Replace { expr, .. } => expr
                .reads()
                .iter()
                .any(|c| aliases.contains(&c.to_ascii_lowercase())),
            _ => false,
        }
    }

    /// Why a bare reference to `column` in the SELECT `owner` cannot be rewritten: an alias of that
    /// SELECT has its name (a lateral alias may be what the name means), or has the name the column
    /// takes and the SELECT reads that name bare.
    fn capture(&self, owner: usize, column: &str, how: &How) -> Option<String> {
        let aliases = self.aliases.get(&owner)?;
        let lower = column.to_ascii_lowercase();
        if aliases.contains(&lower) && matches!(how, How::Rename { .. } | How::Replace { .. }) {
            return Some(format!(
                "an item of the SELECT is called {column}, which a bare {column} may mean instead of the column"
            ));
        }
        let new: Vec<String> = match how {
            How::Rename { to, .. } => vec![to.to_ascii_lowercase()],
            How::Replace { expr, .. } => expr
                .reads()
                .iter()
                .map(|c| c.to_ascii_lowercase())
                .collect(),
            _ => Vec::new(),
        };
        let bare = self.bare.get(&owner);
        new.into_iter()
            .find(|n| aliases.contains(n) && bare.is_some_and(|b| b.contains(n)))
            .map(|n| {
                format!("an item of the SELECT is called {n}, which the SELECT also reads bare, so the new column would be mistaken for it")
            })
    }

    /// Whether a SELECT from `inner` up to, and not including, `outer` reads a table under the
    /// name `qualifier`: a reference written with it there means that table, not the outer one.
    fn shadowed(&self, inner: usize, outer: usize, qualifier: &str) -> bool {
        let mut at = inner;
        while at != outer {
            let select = &self.selects[at];
            if select.binders.iter().any(|b| {
                b.qualifier.eq_ignore_ascii_case(qualifier)
                    || b.alias
                        .as_deref()
                        .is_some_and(|a| a.eq_ignore_ascii_case(qualifier))
                    || b.parts
                        .last()
                        .is_some_and(|p| p.eq_ignore_ascii_case(qualifier))
            }) {
                return true;
            }
            match select.parent {
                Some(parent) => at = parent,
                None => return false,
            }
        }
        false
    }

    fn handle_hit(&mut self, run: &Run, select: usize, binder: usize, statement: usize) {
        let column = self.name_text(run.last);
        let group = self.selects[select].binders[binder].changed.unwrap_or(0);
        let Some(change) = self.groups[group].change(&column).cloned() else {
            return;
        };
        *self.hits.entry(statement).or_default() += 1;
        if let How::Recode { from, to } = &change.how
            && self.recode_pattern(run, statement, from, to).is_some()
        {
            return;
        }
        // Whole of a select item, with or without an alias of its own.
        let owner = self.scan.select[run.first];
        let item = {
            let list = &self.selects[owner].list;
            let at = list.partition_point(|it| it.from <= run.first);
            at.checked_sub(1)
                .map(|i| &list[i])
                .filter(|it| run.last < it.to)
                .cloned()
        };
        let whole = item
            .as_ref()
            .is_some_and(|it| it.from == run.first && it.expr_to == run.last + 1);
        let bare = whole && item.as_ref().is_some_and(|it| it.alias.is_none());
        let start = self.scan.toks[run.first].start;
        let end = self.scan.toks[run.last].end;
        let reference = self.text[start..end].to_string();
        let unqualified = run.names.len() == 1;
        if unqualified && let Some(why) = self.capture(owner, &column, &change.how) {
            self.refuse(statement, why);
            return;
        }
        let qualifier_text = if !unqualified {
            let q_end = self.scan.toks[run.names[run.names.len() - 2]].end;
            let dot = self.text[q_end..]
                .find('.')
                .map_or(q_end, |d| q_end + d + 1);
            self.text[start..dot].to_string()
        } else if matches!(change.how, How::Rename { .. } | How::Replace { .. })
            && (select != owner
                || self.selects[select].binders.len() > 1
                || self.collides(owner, &change.how))
        {
            // A name the new column shares with another table of the SELECT, or with a column of
            // an inner SELECT, must not decide what the reference means.
            let qualifier = &self.selects[select].binders[binder].qualifier;
            if qualifier.is_empty() {
                self.refuse(
                    statement,
                    format!("{column} cannot be told apart from the other tables of its SELECT"),
                );
                return;
            }
            if self.shadowed(owner, select, qualifier) {
                self.refuse(
                    statement,
                    format!(
                        "{qualifier} is also the name of a table of a SELECT between {column} and the one that reads it, so the qualifier would mean that one"
                    ),
                );
                return;
            }
            format!("{qualifier}.")
        } else {
            String::new()
        };
        if matches!(change.how, How::Move { .. })
            && let Some(from) = self.selects[select].from
            && run.first > from
            && run.first
                < self.selects[select].binders[binder]
                    .cond_end
                    .saturating_sub(1)
        {
            // The join that brings the new column is written after the relation, and its `ON`,
            // that it is the new column of: what is read in the `FROM` before it cannot name it.
            self.refuse(
                statement,
                format!(
                    "{column} is read in a join condition that comes before the join its new table needs, so the new table is not yet in scope there"
                ),
            );
            return;
        }
        let alias = match &change.how {
            How::Move { target, .. } => self.join_alias(select, binder, &change.column, target),
            _ => String::new(),
        };
        let alone = whole
            || (run.first > 0
                && self.scan.punct(run.first - 1, b'(')
                && self.scan.punct(run.last + 1, b')'));
        let mut new = self.stand_in(&change, &reference, &qualifier_text, &alias, alone);
        if bare {
            new.push_str(&format!(" AS {}", self.tok(run.last)));
        }
        self.edits.push(Edit {
            start,
            end,
            new,
            statement,
        });
    }

    /// Writes out the `*` of the select item `item` of `select`.
    fn handle_star(&mut self, select: usize, item: &Item, statement: usize) {
        let (star, qualifier) = if self.scan.punct(item.from, b'*') {
            (item.from, None)
        } else if item.from + 2 < item.to
            && self.scan.punct(item.from + 1, b'.')
            && self.scan.punct(item.from + 2, b'*')
            && self.scan.is_name(item.from)
        {
            (item.from + 2, Some(self.name_text(item.from)))
        } else {
            return;
        };
        let binders = self.selects[select].binders.clone();
        let wanted: Vec<usize> = match &qualifier {
            Some(q) => binders
                .iter()
                .enumerate()
                .filter(|(_, b)| self.qualifier_matches(b, std::slice::from_ref(q)))
                .map(|(i, _)| i)
                .collect(),
            None => (0..binders.len()).collect(),
        };
        if !wanted.iter().any(|&b| binders[b].changed.is_some()) {
            return;
        }
        *self.hits.entry(statement).or_default() += 1;
        if item.alias.is_some() || star + 1 != item.to {
            self.refuse(
                statement,
                "a * with EXCLUDE, REPLACE, RENAME or a name after it cannot be written out".into(),
            );
            return;
        }
        let multiple = binders.len() > 1;
        let mut pieces: Vec<String> = Vec::new();
        for &b in &wanted {
            let binder = &binders[b];
            let Some(columns) = binder.columns.as_ref().filter(|_| binder.exact) else {
                self.refuse(
                    statement,
                    format!(
                        "a * reads {}, whose full list of columns the heal does not have (connect the warehouse or give a dbt catalog, which list them), so it cannot be written out",
                        if binder.written.is_empty() { "a relation" } else { binder.written.as_str() }
                    ),
                );
                return;
            };
            let group = binder.changed;
            let joins_added = group.is_some_and(|g| {
                self.groups[g]
                    .changes
                    .iter()
                    .any(|c| matches!(c.how, How::Move { .. }))
            });
            let mut inner: Vec<String> = Vec::new();
            for (at, column) in columns.iter().enumerate() {
                let written = binder.written_columns.get(at).unwrap_or(column);
                let change = group.and_then(|g| self.groups[g].change(column).cloned());
                let Some(change) = change else {
                    inner.push(written.clone());
                    continue;
                };
                let alias = match (&change.how, group) {
                    (How::Move { target, .. }, Some(_)) => {
                        self.join_alias(select, b, column, target)
                    }
                    _ => String::new(),
                };
                let needs_prefix =
                    multiple || joins_added || self.joins.keys().any(|k| k.0 == select);
                let prefix = self.prefix(select, b, needs_prefix);
                let reference = format!("{prefix}{written}");
                let stand = self.stand_in(&change, &reference, &prefix, &alias, true);
                inner.push(format!("\u{0}{stand} AS {written}"));
            }
            let qualified = multiple || joins_added || self.joins.keys().any(|k| k.0 == select);
            let prefix = self.prefix(select, b, qualified);
            for c in inner {
                pieces.push(match c.strip_prefix('\u{0}') {
                    Some(done) => done.to_string(),
                    None => format!("{prefix}{c}"),
                });
            }
        }
        let start = self.scan.toks[item.from].start;
        let end = self.scan.toks[star].end;
        self.edits.push(Edit {
            start,
            end,
            new: pieces.join(", "),
            statement,
        });
    }
}

/// The edits for `text`, which change the columns in `changes` of the tables they name, and the
/// tables the caller knows (`catalog`), which decide what a bare column name belongs to.
pub fn rewrite(text: &str, changes: &[Change], catalog: &[Table]) -> Output {
    // The reader of scopes costs more the deeper brackets nest, so a text that nests them past
    // anything written by hand is refused before it is read.
    let nested = nesting(text);
    if nested > MAX_NESTING {
        return Output {
            statements: vec![Statement {
                index: 0,
                start: 0,
                end: text.len(),
                hits: 0,
                refusal: Some(format!(
                    "the text nests brackets {nested} deep, more than the {MAX_NESTING} a rewrite reads"
                )),
                branch: false,
            }],
            edits: Vec::new(),
        };
    }
    let cell = std::cell::Cell::new(0);
    let scan = Scan::new(text, &cell, usize::MAX / 4);
    let mut groups: Vec<Group> = Vec::new();
    for change in changes {
        let at = groups.iter().position(|g| g.table == change.table);
        let at = at.unwrap_or_else(|| {
            let found = catalog.iter().find(|t| t.parts == change.table);
            groups.push(Group {
                table: change.table.clone(),
                columns: found.map(|t| t.columns.clone()).unwrap_or_default(),
                exact: found.is_some_and(|t| t.exact),
                written: found.map(|t| t.written.clone()).unwrap_or_default(),
                calls: found.map(|t| t.calls.clone()).unwrap_or_default(),
                changes: Vec::new(),
            });
            groups.len() - 1
        });
        groups[at].changes.push(change.clone());
    }
    let toks = scan.toks.len();
    // The statements: split at a `;` outside every bracket.
    let mut bounds: Vec<(usize, usize)> = Vec::new();
    let mut start = 0;
    for i in 0..toks {
        if scan.punct(i, b';') && scan.depth[i] == 0 {
            if i > start {
                bounds.push((start, i));
            }
            start = i + 1;
        }
    }
    if start < toks {
        bounds.push((start, toks));
    }
    let mut stmt_of = vec![0; toks];
    for (n, &(a, b)) in bounds.iter().enumerate() {
        for slot in &mut stmt_of[a..b] {
            *slot = n;
        }
    }
    let mut ctes = BTreeSet::new();
    for i in 1..toks.saturating_sub(2) {
        if scan.is_name(i)
            && scan.word(i + 1, "as")
            && scan.punct(i + 2, b'(')
            && (scan.word(i - 1, "with")
                || scan.punct(i - 1, b',')
                || scan.word(i - 1, "recursive"))
        {
            ctes.insert(unquote(&text[scan.toks[i].start..scan.toks[i].end]));
        }
    }
    let taken: BTreeSet<String> = text
        .split(|c: char| !(c.is_alphanumeric() || c == '_'))
        .map(str::to_ascii_lowercase)
        .collect();
    let mut reader = Reader {
        scan,
        text,
        selects: Vec::new(),
        groups,
        catalog,
        ctes,
        refusals: BTreeMap::new(),
        stmt_of,
        edits: Vec::new(),
        hits: BTreeMap::new(),
        joins: BTreeMap::new(),
        taken,
        aliases: BTreeMap::new(),
        bare: BTreeMap::new(),
        reading: vec![false; bounds.len()],
    };
    let mut output = Output::default();
    let spans: Vec<(usize, usize)> = bounds
        .iter()
        .map(|&(a, b)| (reader.scan.toks[a].start, reader.scan.toks[b - 1].end))
        .collect();

    if let Some((_, _, why)) = reader.scan.unsure {
        for (n, &(start, end)) in spans.iter().enumerate() {
            output.statements.push(Statement {
                index: n,
                start,
                end,
                hits: 0,
                refusal: Some(format!(
                    "the text holds {why}, which dialects read differently"
                )),
                branch: false,
            });
        }
        return output;
    }

    // The selects, in the order their keywords appear, which is how the scan numbers them.
    let selects_at: Vec<usize> = (0..toks)
        .filter(|&i| reader.scan.word(i, "select"))
        .collect();
    let mut enclosing: Vec<Option<usize>> = vec![None; toks];
    let mut stack: Vec<usize> = Vec::new();
    for (i, slot) in enclosing.iter_mut().enumerate() {
        *slot = stack.last().copied();
        if reader.scan.punct(i, b'(') || reader.scan.punct(i, b'[') {
            stack.push(i);
        } else if reader.scan.punct(i, b')') || reader.scan.punct(i, b']') {
            stack.pop();
        }
    }
    for (id, &tok) in selects_at.iter().enumerate() {
        let from = reader.select_from(tok);
        let binders = from.map(|f| reader.binders_of(f)).unwrap_or_default();
        let list = reader.list_items(tok, from);
        let parent = enclosing[tok]
            .map(|open| reader.scan.select[open])
            .filter(|&p| p != id && p < selects_at.len() && selects_at[p] < tok);
        reader.selects.push(Select {
            tok,
            from,
            binders,
            list,
            parent,
        });
    }

    // Aliases that stand for no column.
    let mut alias_toks = BTreeSet::new();
    let mut aliased: Vec<(usize, String)> = Vec::new();
    for (id, sel) in reader.selects.iter().enumerate() {
        for item in &sel.list {
            if let Some(a) = item.alias {
                alias_toks.insert(a);
                // `amount AS amount` names the column it reads: it cannot be mistaken for it.
                let last = item.expr_to.saturating_sub(1);
                let own = (item.expr_to - item.from == 1
                    || (item.expr_to - item.from == 3 && reader.scan.punct(item.from + 1, b'.')))
                    && reader.scan.toks[last].kind == Kind::Word
                    && reader
                        .name_text(last)
                        .eq_ignore_ascii_case(&reader.name_text(a));
                if !own {
                    aliased.push((id, reader.name_text(a)));
                }
            }
        }
    }
    for (id, name) in aliased {
        reader.aliases.entry(id).or_default().insert(name);
    }
    for sel in &reader.selects {
        if sel.binders.iter().any(|x| x.changed.is_some()) {
            let statement = reader.stmt_of[sel.tok];
            reader.reading[statement] = true;
        }
    }
    for i in 0..toks {
        let Some(run) = reader.run(i) else { continue };
        if run.names.len() == 1 && !alias_toks.contains(&i) && reader.is_reference(&run) {
            let owner = reader.scan.select[i];
            let name = reader.name_text(i);
            reader.bare.entry(owner).or_default().insert(name);
        }
    }

    // Stars and references.
    for s in 0..reader.selects.len() {
        let items = reader.selects[s].list.clone();
        for item in items {
            reader.handle_star_if_changed(s, &item);
        }
    }
    let changed_names: BTreeSet<String> = reader
        .groups
        .iter()
        .flat_map(|g| g.changes.iter().map(|c| c.column.to_ascii_lowercase()))
        .collect();
    for i in 0..toks {
        let Some(run) = reader.run(i) else { continue };
        if run.first != i || alias_toks.contains(&run.last) {
            continue;
        }
        if !reader.is_reference(&run) {
            continue;
        }
        let owner = reader.scan.select[i];
        let statement = reader.stmt_of[i];
        if selects_at.get(owner).is_none_or(|&t| t > i) {
            continue;
        }
        if reader.stmt_of[selects_at[owner]] != statement {
            continue;
        }
        let in_using = run.first >= 2
            && reader.scan.punct(run.first - 1, b'(')
            && reader.scan.word(run.first - 2, "using");
        // `USING (column)` names a column of both sides, which has no table to write.
        let using = |reader: &Reader<'_>| {
            let column = reader.name_text(run.last);
            format!(
                "USING ({column}) names the column in both tables of a join, and cannot be rewritten"
            )
        };
        // Only the names of changed columns can be a hit, and finding what each belongs to is the
        // costly part.
        if !changed_names.contains(&reader.name_text(run.last).to_ascii_lowercase()) {
            continue;
        }
        match reader.resolve(owner, &run) {
            Resolved::Not => {}
            Resolved::Refuse(why) => {
                let why = if in_using { using(&reader) } else { why };
                *reader.hits.entry(statement).or_default() += 1;
                reader.refuse(statement, why);
            }
            Resolved::Hit { select, binder } => {
                if in_using {
                    let why = using(&reader);
                    reader.refuse(statement, why);
                    continue;
                }
                reader.handle_hit(&run, select, binder, statement);
            }
        }
    }
    // Reads the file cannot see into.
    for i in 0..toks {
        let statement = reader.stmt_of[i];
        if !reader.hits.contains_key(&statement) && !reader.reading[statement] {
            continue;
        }
        if reader.scan.word(i, "columns") && reader.scan.punct(i + 1, b'(') {
            reader.refuse(
                statement,
                "COLUMNS(...) picks columns by pattern, which a rename or a move can change".into(),
            );
        }
        if reader.is_jinja(i) && call_parts(reader.tok(i)).is_none() {
            let token = reader.tok(i).to_ascii_lowercase();
            let named: Vec<String> = reader
                .groups
                .iter()
                .flat_map(|g| g.changes.iter().map(|c| c.column.clone()))
                .filter(|column| {
                    let name = column.to_ascii_lowercase();
                    token
                        .split(|ch: char| !(ch.is_alphanumeric() || ch == '_'))
                        .any(|w| w == name)
                })
                .collect();
            for column in named {
                let why = format!(
                    "a Jinja expression names {column}, which heal cannot follow through a template"
                );
                reader.refuse(statement, why);
            }
        }
    }
    reader.add_joins();

    let mut edits = std::mem::take(&mut reader.edits);
    edits.sort_by_key(|e| (e.start, e.end));
    for pair in edits.windows(2) {
        if pair[1].start < pair[0].end {
            let statement = pair[1].statement;
            reader.refuse(statement, "two rewrites meet in one place".into());
        }
    }
    let blocks = reader.block_depths();
    let mut branched: BTreeSet<usize> = BTreeSet::new();
    for e in &edits {
        let at = reader
            .scan
            .toks
            .partition_point(|t| t.start <= e.start)
            .saturating_sub(1);
        if blocks.get(at).copied().unwrap_or(0) > 0 {
            branched.insert(e.statement);
        }
    }
    for (n, &(start, end)) in spans.iter().enumerate() {
        output.statements.push(Statement {
            index: n,
            start,
            end,
            hits: reader.hits.get(&n).copied().unwrap_or(0),
            refusal: reader.refusals.get(&n).cloned(),
            branch: branched.contains(&n),
        });
    }
    output.edits = edits
        .into_iter()
        .filter(|e| !reader.refusals.contains_key(&e.statement))
        .collect();
    output
}

impl Reader<'_> {
    /// How many Jinja blocks (`{% if %}`, `{% for %}`, ...) are open at each token.
    fn block_depths(&self) -> Vec<usize> {
        const OPENS: [&str; 10] = [
            "if",
            "for",
            "macro",
            "call",
            "filter",
            "block",
            "with",
            "autoescape",
            "raw",
            "trans",
        ];
        let mut depth = 0usize;
        let mut out = Vec::with_capacity(self.scan.toks.len());
        for t in &self.scan.toks {
            out.push(depth);
            if t.kind != Kind::Jinja || !self.text[t.start..t.end].starts_with("{%") {
                continue;
            }
            let body = self.text[t.start + 2..t.end]
                .trim_start_matches(['-', '+'])
                .trim_start();
            let tag: String = body
                .chars()
                .take_while(|c| c.is_ascii_alphanumeric() || *c == '_')
                .collect();
            let tag = tag.to_ascii_lowercase();
            if OPENS.contains(&tag.as_str()) || (tag == "set" && !body.contains('=')) {
                depth += 1;
            } else if tag.starts_with("end") {
                depth = depth.saturating_sub(1);
            }
        }
        out
    }

    fn handle_star_if_changed(&mut self, select: usize, item: &Item) {
        let statement = self.stmt_of[self.selects[select].tok];
        self.handle_star(select, item, statement);
    }

    fn add_joins(&mut self) {
        let joins: Vec<((usize, usize, String), String)> = self
            .joins
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect();
        for ((select, binder, column), alias) in joins {
            let b = self.selects[select].binders[binder].clone();
            let statement = self.stmt_of[self.selects[select].tok];
            let group = b.changed.unwrap_or(0);
            let moved: Option<(Vec<String>, String, String)> = self.groups[group]
                .changes
                .iter()
                .filter(|c| c.column.eq_ignore_ascii_case(&column))
                .find_map(|c| match &c.how {
                    How::Move {
                        target,
                        via,
                        target_via,
                        ..
                    } => Some((target.clone(), via.clone(), target_via.clone())),
                    _ => None,
                });
            let Some((target, via, target_via)) = moved else {
                continue;
            };
            let written = self.target_written(&b, &target);
            let insert_at = self.scan.toks[b.cond_end.saturating_sub(1)].end;
            self.edits.push(Edit {
                start: insert_at,
                end: insert_at,
                new: format!(
                    " LEFT JOIN {written} AS {alias} ON {}.{via} = {alias}.{target_via}",
                    b.qualifier
                ),
                statement,
            });
        }
    }

    /// The table a column moved to, written the way the file writes the table it moved from.
    fn target_written(&self, from: &Binder, target: &[String]) -> String {
        if from.jinja
            && let Some((function, _)) = call_parts(&from.written)
        {
            // dbt names the table by the names the project gave it, which the catalog holds as
            // the calls that resolve to it; the schema and the identifier may be others.
            let calls = self
                .catalog
                .iter()
                .find(|t| t.parts == target)
                .map(|t| t.calls.as_slice())
                .unwrap_or_default();
            let chosen = calls
                .iter()
                .find(|c| c.starts_with(function))
                .or_else(|| calls.first());
            if let Some((kind, rest)) = chosen.and_then(|c| c.split_once(':')) {
                return match kind {
                    "source" => {
                        let (source, table) = rest.split_once('.').unwrap_or(("", rest));
                        format!("{{{{ source('{source}', '{table}') }}}}")
                    }
                    _ => format!("{{{{ ref('{rest}') }}}}"),
                };
            }
        }
        let n = from.parts.len().clamp(1, target.len());
        target[target.len() - n..].join(".")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn table(key: &str, columns: &[&str]) -> Table {
        Table {
            parts: key.split('.').map(str::to_string).collect(),
            columns: columns.iter().map(|c| (*c).to_string()).collect(),
            exact: true,
            written: Vec::new(),
            calls: key
                .rsplit('.')
                .next()
                .map(|n| format!("ref:{n}"))
                .into_iter()
                .collect(),
        }
    }

    fn change(key: &str, column: &str, how: How) -> Change {
        Change {
            table: key.split('.').map(str::to_string).collect(),
            column: column.to_string(),
            how,
        }
    }

    fn apply(text: &str, out: &Output) -> String {
        let mut new = text.to_string();
        let mut edits: Vec<&Edit> = out.edits.iter().collect();
        edits.sort_by_key(|e| std::cmp::Reverse((e.start, e.end)));
        for e in edits {
            new.replace_range(e.start..e.end, &e.new);
        }
        new
    }

    fn orders() -> Table {
        table(
            "raw.orders",
            &["order_id", "customer_id", "status", "amount"],
        )
    }

    fn rename() -> Change {
        change(
            "raw.orders",
            "amount",
            How::Rename {
                to: "total".into(),
                quoted: false,
                written: None,
            },
        )
    }

    #[test]
    fn a_renamed_column_keeps_its_name_where_a_select_item_is_the_column() {
        let sql = "CREATE TABLE a.b AS SELECT o.order_id, o.amount FROM raw.orders AS o WHERE o.amount > 5;";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "CREATE TABLE a.b AS SELECT o.order_id, o.total AS amount FROM raw.orders AS o WHERE o.total > 5;"
        );
        assert_eq!(out.statements[0].hits, 2);
    }

    #[test]
    fn an_item_with_its_own_name_keeps_it_and_a_bare_name_resolves_in_one_table() {
        let sql = "SELECT sum(amount) AS revenue, amount a2, amount FROM raw.orders";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT sum(total) AS revenue, total a2, total AS amount FROM raw.orders"
        );
    }

    #[test]
    fn a_star_writes_each_column_as_the_caller_quotes_it() {
        let mut orders = orders();
        orders.written = orders.columns.iter().map(|c| format!("\"{c}\"")).collect();
        let sql = "SELECT * FROM raw.orders";
        let out = rewrite(sql, &[rename()], &[orders]);
        assert_eq!(
            apply(sql, &out),
            "SELECT \"order_id\", \"customer_id\", \"status\", total AS \"amount\" FROM raw.orders"
        );
    }

    #[test]
    fn a_star_over_the_table_is_written_out_with_the_old_names() {
        let sql = "SELECT * FROM raw.orders";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT order_id, customer_id, status, total AS amount FROM raw.orders"
        );
        let sql = "SELECT o.* FROM raw.orders o JOIN raw.customers c ON c.id = o.customer_id";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(apply(sql, &out).starts_with(
            "SELECT o.order_id, o.customer_id, o.status, o.total AS amount FROM raw.orders o"
        ));
    }

    #[test]
    fn a_name_two_tables_could_own_is_refused_not_guessed() {
        let sql = "SELECT amount FROM raw.orders o JOIN raw.payments p ON p.order_id = o.order_id";
        let payments = table("raw.payments", &["order_id", "amount"]);
        let out = rewrite(sql, &[rename()], &[orders(), payments]);
        assert!(out.edits.is_empty());
        assert!(
            out.statements[0]
                .refusal
                .as_deref()
                .is_some_and(|r| r.contains("more than one"))
        );
        // A subquery whose columns are not known could hold it too.
        let sql = "SELECT amount FROM raw.orders o JOIN (SELECT 1 AS x) d ON true";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(out.statements[0].refusal.is_some());
    }

    #[test]
    fn other_tables_and_other_columns_are_left_alone() {
        let sql = "SELECT p.amount, o.status FROM raw.orders o JOIN raw.payments p ON p.order_id = o.order_id";
        let payments = table("raw.payments", &["order_id", "amount"]);
        let out = rewrite(sql, &[rename()], &[orders(), payments]);
        assert!(out.edits.is_empty());
        assert_eq!(out.statements[0].refusal, None);
    }

    #[test]
    fn a_derived_replacement_is_written_in_the_new_columns() {
        let ch = change(
            "raw.orders",
            "amount",
            How::Replace {
                expr: Expr::Binary(
                    Box::new(Expr::Column("amount_cents".into())),
                    '/',
                    Box::new(Expr::Number("100".into())),
                ),
                cast: None,
            },
        );
        let sql = "SELECT o.amount, o.amount * 2 AS twice FROM raw.orders o WHERE o.amount > 1";
        let out = rewrite(sql, &[ch], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT o.amount_cents / 100 AS amount, (o.amount_cents / 100) * 2 AS twice FROM raw.orders o WHERE (o.amount_cents / 100) > 1"
        );
    }

    #[test]
    fn a_moved_column_read_before_the_join_that_brings_it_is_refused_and_read_after_it_is_not() {
        let ch = change(
            "raw.orders",
            "status",
            How::Move {
                target: vec!["raw".into(), "customers".into()],
                target_column: "state".into(),
                via: "customer_id".into(),
                target_via: "customer_id".into(),
            },
        );
        let before = "SELECT o.order_id FROM raw.customers c JOIN raw.orders o ON o.customer_id = c.customer_id AND o.status IS NOT NULL";
        let out = rewrite(before, std::slice::from_ref(&ch), &[orders()]);
        assert!(out.edits.is_empty(), "{:?}", out.edits);
        assert!(
            out.statements[0]
                .refusal
                .as_deref()
                .is_some_and(|r| r.contains("join condition")),
            "{:?}",
            out.statements[0].refusal
        );
        let after = "SELECT o.order_id FROM raw.orders o JOIN raw.x ON x.s = o.status";
        let out = rewrite(after, std::slice::from_ref(&ch), &[orders()]);
        assert!(out.statements[0].refusal.is_none());
        assert_eq!(
            apply(after, &out),
            "SELECT o.order_id FROM raw.orders o LEFT JOIN raw.customers AS heal_customers ON o.customer_id = heal_customers.customer_id JOIN raw.x ON x.s = heal_customers.state"
        );
    }

    #[test]
    fn a_new_name_that_is_an_alias_of_the_select_is_written_with_its_table() {
        let sql = "SELECT amount * 100 AS total, order_id FROM raw.orders WHERE amount > 5";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(
            out.statements[0].refusal.is_none(),
            "{:?}",
            out.statements[0]
        );
        assert_eq!(
            apply(sql, &out),
            "SELECT orders.total * 100 AS total, order_id FROM raw.orders WHERE orders.total > 5"
        );
        // With no alias of that name the reference stays bare.
        let sql = "SELECT amount * 100 AS cents FROM raw.orders WHERE amount > 5";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT total * 100 AS cents FROM raw.orders WHERE total > 5"
        );
    }

    #[test]
    fn a_from_of_very_many_relations_is_refused_for_the_names_it_cannot_afford_to_place() {
        let tables: Vec<String> = (0..300)
            .map(|i| format!("JOIN raw.t{i} ON 1 = 1"))
            .collect();
        let sql = format!("SELECT amount FROM raw.orders {}", tables.join(" "));
        let out = rewrite(&sql, &[rename()], &[orders()]);
        assert!(out.edits.is_empty());
        assert!(
            out.statements[0]
                .refusal
                .as_deref()
                .is_some_and(|r| r.contains("more than 256 relations")),
            "{:?}",
            out.statements[0].refusal
        );
        // A select that never names a changed column costs nothing to place.
        let sql = format!("SELECT order_id FROM raw.orders {}", tables.join(" "));
        let out = rewrite(&sql, &[rename()], &[orders()]);
        assert!(out.statements[0].refusal.is_none());
    }

    #[test]
    fn an_item_that_is_the_column_under_its_own_name_is_not_a_capture() {
        let sql = "SELECT amount AS amount, amount * 2 AS twice FROM raw.orders";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(
            out.statements[0].refusal.is_none(),
            "{:?}",
            out.statements[0]
        );
        assert_eq!(
            apply(sql, &out),
            "SELECT total AS amount, total * 2 AS twice FROM raw.orders"
        );
        let sql = "SELECT o.amount AS amount FROM raw.orders o";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT o.total AS amount FROM raw.orders o"
        );
        // Another expression under the name is still what a bare reference may mean.
        let sql = "SELECT order_id AS amount, amount * 2 AS twice FROM raw.orders";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(out.statements[0].refusal.is_some());
    }

    #[test]
    fn a_moved_column_is_read_through_a_join_added_once() {
        let ch = change(
            "raw.orders",
            "status",
            How::Move {
                target: vec!["raw".into(), "customers".into()],
                target_column: "state".into(),
                via: "customer_id".into(),
                target_via: "customer_id".into(),
            },
        );
        let sql = "SELECT o.status, upper(o.status) AS up FROM raw.orders o LEFT JOIN raw.x ON x.id = o.order_id WHERE o.order_id > 1";
        let out = rewrite(sql, &[ch], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT heal_customers.state AS status, upper(heal_customers.state) AS up FROM raw.orders o LEFT JOIN raw.customers AS heal_customers ON o.customer_id = heal_customers.customer_id LEFT JOIN raw.x ON x.id = o.order_id WHERE o.order_id > 1"
        );
    }

    #[test]
    fn a_recoded_value_is_changed_in_comparisons_and_mapped_back_elsewhere() {
        let ch = change(
            "raw.orders",
            "status",
            How::Recode {
                from: Literal::Text("completed".into()),
                to: Literal::Text("done".into()),
            },
        );
        let sql = "SELECT o.status, count(*) FROM raw.orders o WHERE o.status = 'completed' AND o.status NOT IN ('completed', 'x') AND 'pending' <> o.status AND o.status IS NOT NULL GROUP BY o.status";
        let out = rewrite(sql, &[ch], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT CASE WHEN o.status = 'done' THEN 'completed' ELSE o.status END AS status, count(*) FROM raw.orders o WHERE o.status = 'done' AND o.status NOT IN ('done', 'x') AND 'pending' <> o.status AND o.status IS NOT NULL GROUP BY CASE WHEN o.status = 'done' THEN 'completed' ELSE o.status END"
        );
    }

    #[test]
    fn an_ordering_with_the_literal_on_the_left_is_not_an_equality() {
        let ch = change(
            "raw.orders",
            "status",
            How::Recode {
                from: Literal::Text("completed".into()),
                to: Literal::Text("done".into()),
            },
        );
        for op in ["<=", ">=", "<", ">", "!>", "!<"] {
            let sql = format!("SELECT order_id FROM raw.orders o WHERE 'completed' {op} o.status");
            let out = rewrite(&sql, std::slice::from_ref(&ch), &[orders()]);
            let new = apply(&sql, &out);
            assert!(
                new.contains(&format!("'completed' {op} CASE WHEN o.status = 'done'")),
                "{op}: {new}"
            );
        }
    }

    #[test]
    fn a_field_after_a_colon_is_not_a_column() {
        let sql = "SELECT o.amount, try_parse_json(payload):amount AS a, payload:amount::int AS b, payload:x.amount AS c, o.amount::int AS d FROM raw.orders o WHERE o.status = :amount";
        let out = rewrite(sql, &[rename()], &[orders()]);
        let new = apply(sql, &out);
        assert_eq!(
            new,
            "SELECT o.total AS amount, try_parse_json(payload):amount AS a, payload:amount::int AS b, payload:x.amount AS c, o.total::int AS d FROM raw.orders o WHERE o.status = :amount"
        );
    }

    #[test]
    fn an_edit_inside_a_jinja_block_is_marked_as_one() {
        let inside = "SELECT o.order_id FROM raw.orders o\n{% if is_incremental() %}WHERE o.amount > 1{% endif %}";
        let out = rewrite(inside, &[rename()], &[orders()]);
        assert!(!out.edits.is_empty() && out.statements[0].branch);
        let outside = "SELECT o.amount FROM raw.orders o\n{% if is_incremental() %}WHERE o.order_id > 1{% endif %}";
        let out = rewrite(outside, &[rename()], &[orders()]);
        assert!(!out.edits.is_empty() && !out.statements[0].branch);
        let after = "{% set x = 1 %}SELECT o.amount FROM raw.orders o";
        let out = rewrite(after, &[rename()], &[orders()]);
        assert!(!out.statements[0].branch);
    }

    #[test]
    fn a_call_is_the_table_dbt_resolves_it_to_and_no_other_of_the_same_last_name() {
        let ch = change(
            "raw.orders",
            "amount",
            How::Rename {
                to: "total".into(),
                quoted: false,
                written: None,
            },
        );
        let mut source = table("raw.orders", &["order_id", "amount"]);
        source.calls = vec!["source:shop_raw.orders".into()];
        let sql = "select amount from {{ source('shop_raw', 'orders') }}";
        let out = rewrite(
            sql,
            std::slice::from_ref(&ch),
            std::slice::from_ref(&source),
        );
        assert_eq!(
            apply(sql, &out),
            "select total AS amount from {{ source('shop_raw', 'orders') }}"
        );
        let sql = "select amount from {{ ref('orders') }}";
        let out = rewrite(
            sql,
            std::slice::from_ref(&ch),
            std::slice::from_ref(&source),
        );
        assert!(out.edits.is_empty() && out.statements[0].hits == 0);
    }

    #[test]
    fn jinja_relations_and_ctes_are_followed() {
        let sql = "with source as (\n select * from {{ ref('raw_orders') }}\n),\nrenamed as (\n select amount as a from source\n)\nselect * from renamed";
        let ch = change(
            "jaffle.main.raw_orders",
            "amount",
            How::Rename {
                to: "total".into(),
                quoted: false,
                written: None,
            },
        );
        let cat = table("jaffle.main.raw_orders", &["id", "amount"]);
        let out = rewrite(sql, &[ch], &[cat]);
        let new = apply(sql, &out);
        assert!(
            new.contains("select id, total AS amount from {{ ref('raw_orders') }}"),
            "{new}"
        );
        assert!(new.contains("select amount as a from source"), "{new}");
    }

    #[test]
    fn what_cannot_be_followed_is_refused_with_its_reason() {
        for (sql, wants) in [
            ("SELECT * EXCLUDE (status) FROM raw.orders", "EXCLUDE"),
            (
                "SELECT a.* FROM raw.x a JOIN raw.orders b USING (amount)",
                "USING",
            ),
            (
                "SELECT o.amount, COLUMNS('a.*') FROM raw.orders o",
                "COLUMNS",
            ),
            (
                "SELECT o.amount, '{{ \"amount\" }}' FROM raw.orders o WHERE {% if amount %}1{% endif %}",
                "Jinja",
            ),
        ] {
            let out = rewrite(sql, &[rename()], &[orders()]);
            let why = out.statements[0].refusal.clone().unwrap_or_default();
            assert!(
                why.contains(wants) || (wants == "Jinja" && why.contains("Jinja")),
                "{sql}: {why:?}"
            );
            assert!(out.edits.is_empty(), "{sql}");
        }
    }

    #[test]
    fn a_statement_is_refused_alone() {
        let sql = "SELECT * EXCLUDE (x) FROM raw.orders; SELECT o.amount FROM raw.orders o;";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(out.statements[0].refusal.is_some());
        assert!(out.statements[1].refusal.is_none());
        assert_eq!(out.edits.len(), 1);
        assert_eq!(out.edits[0].statement, 1);
    }

    #[test]
    fn a_correlated_subquery_reads_the_outer_alias() {
        let sql = "SELECT o.order_id FROM raw.orders o WHERE EXISTS (SELECT 1 FROM raw.payments p WHERE p.order_id = o.order_id AND p.amount = o.amount)";
        let payments = table("raw.payments", &["order_id", "amount"]);
        let out = rewrite(sql, &[rename()], &[orders(), payments]);
        assert!(apply(sql, &out).ends_with("AND p.amount = o.total)"));
    }

    fn inexact(key: &str, columns: &[&str]) -> Table {
        Table {
            exact: false,
            written: Vec::new(),
            ..table(key, columns)
        }
    }

    #[test]
    fn a_star_is_written_out_only_from_a_list_the_project_declares() {
        let sql = "SELECT * FROM raw.orders";
        let out = rewrite(
            sql,
            &[rename()],
            &[inexact("raw.orders", &["order_id", "amount"])],
        );
        assert!(out.edits.is_empty());
        let why = out.statements[0].refusal.as_deref().unwrap_or_default();
        assert!(why.contains("full list of columns"), "{why}");
        // Beside a changed table, a star over a relation of unknown columns is refused too.
        let sql = "SELECT * FROM raw.orders o JOIN raw.customers c ON c.id = o.customer_id";
        let out = rewrite(
            sql,
            &[rename()],
            &[orders(), inexact("raw.customers", &["id"])],
        );
        assert!(out.statements[0].refusal.is_some());
    }

    #[test]
    fn a_name_that_is_not_plain_never_reaches_the_text() {
        // The grammar refuses such a name; the rewrite writes the name it is given and no more.
        let ch = change(
            "raw.orders",
            "amount",
            How::Rename {
                to: "Total".into(),
                quoted: true,
                written: None,
            },
        );
        let sql = "SELECT o.amount FROM raw.orders o";
        let out = rewrite(sql, &[ch], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT o.\"Total\" AS amount FROM raw.orders o"
        );
    }

    #[test]
    fn a_bare_reference_is_qualified_when_another_table_could_own_the_new_name() {
        let payments = table("raw.payments", &["order_id", "total"]);
        let sql = "SELECT amount FROM raw.orders o JOIN raw.payments p ON p.order_id = o.order_id";
        let out = rewrite(sql, &[rename()], &[orders(), payments.clone()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT o.total AS amount FROM raw.orders o JOIN raw.payments p ON p.order_id = o.order_id"
        );
        // A reference to the outer table from a subquery is qualified, so an inner column called
        // total does not capture it.
        let sql = "SELECT (SELECT max(p.order_id) FROM raw.payments p WHERE p.order_id > amount) AS m FROM raw.orders o";
        let out = rewrite(sql, &[rename()], &[orders(), payments]);
        assert!(apply(sql, &out).contains("p.order_id > o.total"));
    }

    #[test]
    fn an_alias_that_a_bare_name_may_mean_is_refused() {
        // A lateral alias: the second item reads `amount`, which may be the alias.
        let sql = "SELECT o.status AS amount, amount * 2 AS twice FROM raw.orders o";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(out.edits.is_empty() && out.statements[0].refusal.is_some());
        // The new name is also an alias that the select reads bare.
        let sql = "SELECT amount * 2 AS total, total + 1 AS x FROM raw.orders";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert!(out.edits.is_empty() && out.statements[0].refusal.is_some());
        // The usual alias, the column's own name, is not in the way.
        let sql = "SELECT o.amount AS amount FROM raw.orders o";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT o.total AS amount FROM raw.orders o"
        );
    }

    #[test]
    fn the_name_of_a_named_argument_is_not_a_reference() {
        let sql = "SELECT STRUCT_PACK(amount := o.amount) AS s FROM raw.orders o";
        let out = rewrite(sql, &[rename()], &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT STRUCT_PACK(amount := o.total) AS s FROM raw.orders o"
        );
    }

    #[test]
    fn a_literal_that_is_part_of_a_larger_expression_is_mapped_back_not_replaced() {
        let ch = change(
            "raw.orders",
            "status",
            How::Recode {
                from: Literal::Text("completed".into()),
                to: Literal::Text("done".into()),
            },
        );
        for sql in [
            "SELECT 1 FROM raw.orders o WHERE 'x' || 'completed' = o.status",
            "SELECT 1 FROM raw.orders o WHERE o.status = 'completed' || ''",
            "SELECT 1 FROM raw.orders o WHERE o.status = 'completed' COLLATE nocase",
            "SELECT 1 FROM raw.orders o WHERE o.status = 'completed'::text",
        ] {
            let out = rewrite(sql, std::slice::from_ref(&ch), &[orders()]);
            let new = apply(sql, &out);
            assert!(
                new.contains("CASE WHEN o.status = 'done' THEN 'completed' ELSE o.status END"),
                "{new}"
            );
            assert!(
                !new.contains("'done' ||") && !new.contains("|| 'done'"),
                "{new}"
            );
        }
    }

    #[test]
    fn many_statements_and_items_are_read_in_linear_time() {
        // A ratio of two sizes, so a slow or emulated machine does not fail it: four times the
        // statements take about four times as long, where a quadratic read takes sixteen.
        let time = |statements: usize, items: usize| {
            let text = format!(
                "{}SELECT {} FROM raw.orders o;\n",
                "SELECT 1 FROM t;\n".repeat(statements),
                vec!["o.amount"; items].join(", ")
            );
            let fastest = (0..3)
                .map(|_| {
                    let started = std::time::Instant::now();
                    let out = rewrite(&text, &[rename()], &[orders()]);
                    let elapsed = started.elapsed();
                    assert_eq!(out.edits.len(), items);
                    elapsed
                })
                .min()
                .unwrap_or_default();
            fastest.as_secs_f64()
        };
        let (small, large) = (time(4_000, 2_000), time(16_000, 8_000));
        assert!(large < small * 12.0, "{small} s, then {large} s");
    }

    #[test]
    fn a_text_nested_past_anything_written_by_hand_is_refused_unread() {
        let sql = format!(
            "SELECT {}amount{} FROM raw.orders",
            "(".repeat(100_000),
            ")".repeat(100_000)
        );
        let out = rewrite(&sql, &[rename()], &[orders()]);
        assert!(out.edits.is_empty());
        assert!(
            out.statements[0]
                .refusal
                .as_deref()
                .is_some_and(|r| r.contains("nests brackets"))
        );
        let sql = format!(
            "SELECT {}amount{} FROM raw.orders",
            "(".repeat(100),
            ")".repeat(100)
        );
        assert_eq!(rewrite(&sql, &[rename()], &[orders()]).edits.len(), 1);
    }

    #[test]
    fn nesting_is_counted_from_the_tokens_so_a_closing_bracket_in_text_hides_nothing() {
        let hidden_in_a_string = format!(
            "SELECT {}amount{} FROM raw.orders",
            "(')' || ".repeat(600),
            ")".repeat(600)
        );
        let hidden_in_a_comment = format!(
            "SELECT {}amount{} FROM raw.orders",
            "( -- )\n".repeat(600),
            ")".repeat(600)
        );
        for sql in [hidden_in_a_string, hidden_in_a_comment] {
            let out = rewrite(&sql, &[rename()], &[orders()]);
            assert!(out.edits.is_empty());
            assert!(
                out.statements[0]
                    .refusal
                    .as_deref()
                    .is_some_and(|r| r.contains("nests brackets")),
                "{:?}",
                out.statements[0].refusal
            );
        }
        // Brackets that are only text are not nesting.
        let sql = format!(
            "SELECT amount, '{}' AS s FROM raw.orders",
            "(".repeat(5_000)
        );
        assert_eq!(rewrite(&sql, &[rename()], &[orders()]).edits.len(), 1);
    }

    #[test]
    fn a_division_is_cast_to_the_type_of_the_column_it_replaces() {
        let ch = change(
            "raw.orders",
            "amount",
            How::Replace {
                expr: Expr::Binary(
                    Box::new(Expr::Column("amount_cents".into())),
                    '/',
                    Box::new(Expr::Number("100".into())),
                ),
                cast: Some(Cast {
                    wide: Some("DECIMAL(38, 8)".into()),
                    back: Some("DECIMAL(12, 2)".into()),
                }),
            },
        );
        let out = rewrite(
            "SELECT amount, amount * 2 AS twice FROM raw.orders",
            std::slice::from_ref(&ch),
            &[orders()],
        );
        let sql = apply("SELECT amount, amount * 2 AS twice FROM raw.orders", &out);
        assert_eq!(
            sql,
            "SELECT CAST(CAST(amount_cents AS DECIMAL(38, 8)) / 100 AS DECIMAL(12, 2)) AS amount, \
             CAST(CAST(amount_cents AS DECIMAL(38, 8)) / 100 AS DECIMAL(12, 2)) * 2 AS twice FROM raw.orders"
        );
    }

    #[test]
    fn a_quotient_without_a_wide_type_is_still_cast_back() {
        let ch = change(
            "raw.orders",
            "amount",
            How::Replace {
                expr: Expr::Binary(
                    Box::new(Expr::Column("amount_cents".into())),
                    '/',
                    Box::new(Expr::Number("100".into())),
                ),
                cast: Some(Cast {
                    wide: None,
                    back: Some("INT".into()),
                }),
            },
        );
        let sql = "SELECT amount FROM raw.orders";
        let out = rewrite(sql, std::slice::from_ref(&ch), &[orders()]);
        assert_eq!(
            apply(sql, &out),
            "SELECT CAST(amount_cents / 100 AS INT) AS amount FROM raw.orders"
        );
    }

    fn joined() -> Vec<Table> {
        vec![
            orders(),
            table("raw.payments", &["payment_id", "order_id", "paid"]),
            table("raw.customers", &["customer_id", "segment"]),
            table("archive.orders", &["order_id", "paid"]),
        ]
    }

    #[test]
    fn a_qualifier_that_an_inner_select_binds_to_another_table_is_refused() {
        for sql in [
            "SELECT order_id FROM raw.orders o WHERE EXISTS (SELECT 1 FROM raw.payments o WHERE o.paid > amount)",
            "SELECT order_id FROM raw.orders WHERE EXISTS (SELECT 1 FROM archive.orders WHERE archive.orders.paid > amount)",
            "SELECT r.order_id FROM raw.orders r WHERE EXISTS (SELECT 1 FROM raw.payments r2 JOIN raw.customers r ON r.customer_id = r2.order_id WHERE r2.order_id > amount)",
        ] {
            let out = rewrite(sql, &[rename()], &joined());
            assert!(out.statements[0].refusal.is_some(), "{sql}");
            assert!(out.edits.is_empty(), "{sql}");
        }
    }

    #[test]
    fn a_qualifier_no_inner_select_binds_is_written() {
        let sql = "SELECT o.order_id FROM raw.orders o WHERE EXISTS (SELECT 1 FROM raw.payments p WHERE p.paid > amount)";
        let out = rewrite(sql, &[rename()], &joined());
        assert!(out.statements[0].refusal.is_none());
        assert!(apply(sql, &out).contains("p.paid > o.total"));
    }
}

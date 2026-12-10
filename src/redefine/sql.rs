//! Where the parts of a definition sit in the text of SQL: the conditions of a `WHERE` clause or
//! of a `CASE WHEN`, one for each term joined by `AND`, and the expression of a `SELECT` item
//! that is given a name.
//!
//! The text is cut into tokens and nothing is parsed or evaluated. Strings, quoted names and
//! comments are skipped over whole, and Jinja (`{{ }}`, `{% %}`) is one opaque token, so a
//! predicate that holds Jinja is reported as such and is never cut in the middle of a tag. The
//! spans are byte offsets into the text given, which a rewrite replaces and leaves the rest of
//! the file alone.

use super::{Site, SiteKind};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(crate) enum Kind {
    Word,
    Quoted,
    Str,
    Punct,
    Jinja,
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct Tok {
    pub(crate) kind: Kind,
    pub(crate) start: usize,
    pub(crate) end: usize,
}

fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b == b'$' || b >= 0x80
}

/// The end of the quoted run that starts at `at`, where `close` ends it and a doubled `close`
/// stays inside it (`'it''s'`). A run left open ends with the text.
fn quoted_end(bytes: &[u8], at: usize, close: u8) -> usize {
    let mut i = at + 1;
    while i < bytes.len() {
        if bytes[i] == close {
            if bytes.get(i + 1) == Some(&close) {
                i += 2;
                continue;
            }
            return i + 1;
        }
        i += 1;
    }
    bytes.len()
}

/// Whether a backslash stands before `close` inside the run `at..end`: some dialects read that as
/// an escape, so where the run ends is not certain.
fn escapes_quote(bytes: &[u8], at: usize, end: usize, close: u8) -> bool {
    bytes[at + 1..end.saturating_sub(1).max(at + 1)]
        .windows(2)
        .any(|w| w[0] == b'\\' && w[1] == close)
        || (end >= at + 3 && bytes[end - 1] == close && bytes[end - 2] == b'\\')
}

fn find(bytes: &[u8], from: usize, needle: &[u8]) -> Option<usize> {
    bytes
        .get(from..)?
        .windows(needle.len())
        .position(|w| w == needle)
        .map(|p| p + from)
}

/// The tokens of `text` that are not whitespace or comments (a Jinja comment included), and the
/// first place that dialects read differently, if there is one.
fn tokens(text: &str) -> (Vec<Tok>, Option<(usize, usize, &'static str)>) {
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let mut unsure = None;
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        let next = bytes.get(i + 1).copied();
        if b.is_ascii_whitespace() {
            i += 1;
        } else if b == b'-' && next == Some(b'-') {
            i = bytes[i..]
                .iter()
                .position(|&c| c == b'\n')
                .map_or(bytes.len(), |p| i + p);
        } else if b == b'/' && next == Some(b'*') {
            i = find(bytes, i + 2, b"*/").map_or(bytes.len(), |p| p + 2);
        } else if b == b'{' && matches!(next, Some(b'{' | b'%' | b'#')) {
            let close: &[u8] = match next {
                Some(b'{') => b"}}",
                Some(b'%') => b"%}",
                _ => b"#}",
            };
            let end = find(bytes, i + 2, close).map_or(bytes.len(), |p| p + 2);
            if next != Some(b'#') {
                out.push(Tok {
                    kind: Kind::Jinja,
                    start: i,
                    end,
                });
            }
            i = end;
        } else if b == b'\'' {
            let end = quoted_end(bytes, i, b'\'');
            if unsure.is_none() && escapes_quote(bytes, i, end, b'\'') {
                unsure = Some((i, end, "a backslash before a quote"));
            }
            out.push(Tok {
                kind: Kind::Str,
                start: i,
                end,
            });
            i = end;
        } else if b == b'"' || b == b'`' {
            let end = quoted_end(bytes, i, b);
            if unsure.is_none() && escapes_quote(bytes, i, end, b) {
                unsure = Some((i, end, "a backslash before a quote"));
            }
            out.push(Tok {
                kind: Kind::Quoted,
                start: i,
                end,
            });
            i = end;
        } else if b == b'$' && next == Some(b'{') {
            // A LookML reference, `${TABLE}` or `${field}`, is read as one word.
            let mut end = bytes[i..]
                .iter()
                .position(|&c| c == b'}')
                .map_or(bytes.len(), |p| i + p + 1);
            while end < bytes.len() && (is_word_byte(bytes[end]) || bytes[end] == b'.') {
                end += 1;
            }
            out.push(Tok {
                kind: Kind::Word,
                start: i,
                end,
            });
            i = end;
        } else if b == b'#' {
            // A comment in MySQL and BigQuery, an operator in PostgreSQL.
            if unsure.is_none() {
                unsure = Some((i, i + 1, "a # that is a comment in some dialects"));
            }
            out.push(Tok {
                kind: Kind::Punct,
                start: i,
                end: i + 1,
            });
            i += 1;
        } else if is_word_byte(b) {
            let mut end = i;
            while end < bytes.len() && is_word_byte(bytes[end]) {
                end += 1;
            }
            if unsure.is_none() && b == b'$' && end - i >= 2 && bytes[end - 1] == b'$' {
                unsure = Some((i, end, "a dollar-quoted string"));
            }
            out.push(Tok {
                kind: Kind::Word,
                start: i,
                end,
            });
            i = end;
        } else {
            out.push(Tok {
                kind: Kind::Punct,
                start: i,
                end: i + 1,
            });
            i += 1;
        }
    }
    (out, unsure)
}

/// The byte offset at which each line of `text` starts.
pub(super) fn line_starts(text: &str) -> Vec<usize> {
    std::iter::once(0)
        .chain(
            text.bytes()
                .enumerate()
                .filter(|&(_, b)| b == b'\n')
                .map(|(i, _)| i + 1),
        )
        .collect()
}

/// The line, from 1, that holds byte `offset`, by a search in [`line_starts`].
pub(super) fn line_at(starts: &[usize], offset: usize) -> usize {
    starts.partition_point(|&s| s <= offset)
}

/// The words that end the list of tables of a `FROM`.
pub(crate) const CLAUSE: [&str; 11] = [
    "where",
    "group",
    "order",
    "having",
    "limit",
    "qualify",
    "window",
    "union",
    "except",
    "intersect",
    "offset",
];

/// What a select reads from.
#[derive(Clone, Default)]
struct Shape {
    /// Anything but one named relation, or a select nested where outer relations are in scope.
    joined: bool,
    from_jinja: bool,
    /// The names a column of this select may be qualified with: the alias of each relation in its
    /// own `FROM`, or the last part of its name when it has none.
    binders: Vec<super::Binder>,
}

/// The most brackets open at once in `text`, as its tokens see them: a bracket inside a string, a
/// quoted name or a comment is not one. It costs one pass, and the reader of scopes does not.
pub(crate) fn nesting(text: &str) -> usize {
    let (toks, _) = tokens(text);
    let bytes = text.as_bytes();
    let (mut depth, mut deepest) = (0usize, 0usize);
    for t in toks.iter().filter(|t| t.kind == Kind::Punct) {
        match bytes[t.start] {
            b'(' | b'[' => {
                depth += 1;
                deepest = deepest.max(depth);
            }
            b')' | b']' => depth = depth.saturating_sub(1),
            _ => {}
        }
    }
    deepest
}

pub(crate) struct Scan<'a> {
    pub(crate) text: &'a str,
    starts: Vec<usize>,
    pub(crate) toks: Vec<Tok>,
    /// The depth of parentheses before each token.
    pub(crate) depth: Vec<usize>,
    /// The `SELECT` each token is in, numbered from 0 in the order they open.
    pub(crate) select: Vec<usize>,
    /// Whether each select, by its number, reads from anything but one named relation, and
    /// whether its `FROM` holds a Jinja statement.
    joined: Vec<Shape>,
    /// The token that closes each opening bracket, or the end of the tokens if it is not closed.
    pub(crate) close: Vec<usize>,
    /// The bytes of text the sites hold so far, and the most they may: nested text is repeated in
    /// each site that holds it, so what is nested deeply would otherwise cost the square of it.
    spent: &'a std::cell::Cell<usize>,
    limit: usize,
    pub(crate) unsure: Option<(usize, usize, &'static str)>,
}

impl<'a> Scan<'a> {
    pub(crate) fn new(text: &'a str, spent: &'a std::cell::Cell<usize>, limit: usize) -> Self {
        let (toks, unsure) = tokens(text);
        let mut depth = Vec::with_capacity(toks.len());
        let mut select = Vec::with_capacity(toks.len());
        let mut open: Vec<(usize, usize)> = Vec::new();
        let mut opened = 0usize;
        let mut starts_at: Vec<(usize, Option<usize>)> = Vec::new();
        let mut parens: Vec<usize> = Vec::new();
        let mut parent: Vec<Option<usize>> = vec![None; toks.len()];
        let mut d = 0usize;
        for t in &toks {
            depth.push(d);
            let is_select =
                t.kind == Kind::Word && text[t.start..t.end].eq_ignore_ascii_case("select");
            while open
                .last()
                .is_some_and(|&(od, _)| od > d || (is_select && od == d))
            {
                open.pop();
            }
            if is_select {
                open.push((d, opened));
                starts_at.push((select.len(), parens.last().copied()));
                opened += 1;
            }
            select.push(open.last().map_or(0, |&(_, id)| id));
            if t.kind == Kind::Punct {
                match text.as_bytes()[t.start] {
                    b'(' | b'[' => {
                        d += 1;
                        parent[select.len() - 1] = parens.last().copied();
                        parens.push(select.len() - 1);
                    }
                    b')' | b']' => {
                        d = d.saturating_sub(1);
                        parens.pop();
                    }
                    _ => {}
                }
            }
        }
        let mut close = vec![toks.len(); toks.len()];
        let mut stack: Vec<usize> = Vec::new();
        for (i, t) in toks.iter().enumerate() {
            if t.kind != Kind::Punct {
                continue;
            }
            match text.as_bytes()[t.start] {
                b'(' | b'[' => stack.push(i),
                b')' | b']' => {
                    if let Some(open) = stack.pop() {
                        close[open] = i;
                    }
                }
                _ => {}
            }
        }
        let mut scan = Self {
            text,
            starts: line_starts(text),
            toks,
            depth,
            select,
            close,
            joined: Vec::new(),
            spent,
            limit,
            unsure,
        };
        // A bracket is in the scope of the select around it when its own context says so, or when
        // the bracket around it is: a derived table or a CTE inside a `LATERAL` still sees it.
        let mut corr = vec![false; scan.toks.len()];
        for i in 0..scan.toks.len() {
            if scan.punct(i, b'(') || scan.punct(i, b'[') {
                corr[i] = scan.sees_outer_relations(i) || parent[i].is_some_and(|p| corr[p]);
            }
        }
        scan.joined = starts_at
            .iter()
            .map(|&(at, open)| scan.shape(at, open.is_some_and(|o| corr[o])))
            .collect();
        scan
    }

    /// The tokens of `from..to` that are at the depth of `from`: a bracket is one token, and what
    /// it holds is not visited, so that a text nested deeply is walked once, not once for each
    /// level.
    pub(crate) fn own(&self, from: usize, to: usize) -> impl Iterator<Item = usize> + '_ {
        let mut i = from;
        let to = to.min(self.toks.len());
        std::iter::from_fn(move || {
            if i >= to {
                return None;
            }
            let at = i;
            i = if self.punct(at, b'(') || self.punct(at, b'[') {
                self.close[at] + 1
            } else {
                at + 1
            };
            Some(at)
        })
    }

    /// Whether token `i` is a name: a word, or a quoted name. A Jinja expression is one only when
    /// it names a table the way dbt does (`source(...)`, `ref(...)`, `this`): any other macro may
    /// write a whole list of tables, aliases and joins.
    pub(crate) fn is_name(&self, i: usize) -> bool {
        const NOT: [&str; 12] = [
            "join", "inner", "left", "right", "full", "cross", "natural", "outer", "on", "using",
            "lateral", "where",
        ];
        self.toks.get(i).is_some_and(|t| match t.kind {
            Kind::Quoted => true,
            Kind::Word => !NOT.iter().any(|w| self.word(i, w)),
            _ => false,
        })
    }

    /// Whether token `i` is a Jinja expression that is only the name of one relation.
    pub(crate) fn is_relation_call(&self, i: usize) -> bool {
        let Some(t) = self.toks.get(i).filter(|t| t.kind == Kind::Jinja) else {
            return false;
        };
        let Some(inner) = self.text[t.start..t.end]
            .strip_prefix("{{")
            .and_then(|s| s.strip_suffix("}}"))
        else {
            return false;
        };
        let inner = inner.trim_matches(|c: char| c.is_whitespace() || c == '-' || c == '+');
        if inner == "this" {
            return true;
        }
        let Some(args) = ["source", "ref"]
            .iter()
            .find_map(|f| inner.strip_prefix(f))
            .map(str::trim_start)
            .and_then(|r| r.strip_prefix('('))
        else {
            return false;
        };
        // The call must end where the expression does, not open another.
        let (mut depth, mut quote) = (1usize, None::<char>);
        for (n, c) in args.char_indices() {
            match (quote, c) {
                (Some(q), c) if c == q => quote = None,
                (Some(_), _) => {}
                (None, '\'' | '"') => quote = Some(c),
                (None, '(') => depth += 1,
                (None, ')') => {
                    depth -= 1;
                    if depth == 0 {
                        return args[n + 1..].trim().is_empty();
                    }
                }
                _ => {}
            }
        }
        false
    }

    pub(crate) fn is_alias(&self, i: usize) -> bool {
        const NOT: [&str; 12] = [
            "tablesample",
            "pivot",
            "unpivot",
            "for",
            "at",
            "final",
            "sample",
            "match_recognize",
            "window",
            "group",
            "order",
            "having",
        ];
        self.is_name(i)
            && !NOT.iter().any(|w| self.word(i, w))
            && !CLAUSE.iter().any(|w| self.word(i, w))
    }

    /// The text of tokens `from..=to`, as the file writes it.
    pub(crate) fn written(&self, from: usize, to: usize) -> String {
        self.text[self.toks[from].start..self.toks[to].end].to_string()
    }

    /// The relation that starts at token `k`: where it ends, and its name as written when it is
    /// one (`raw.orders`, quotes and all). A table function is not one.
    pub(crate) fn relation(&self, k: usize) -> Option<(usize, Option<String>)> {
        if self.punct(k, b'(') {
            return (self.word(k + 1, "select") || self.word(k + 1, "with"))
                .then(|| (self.close[k] + 1, None));
        }
        if self.is_relation_call(k) {
            return Some((k + 1, None));
        }
        if !self.is_name(k) {
            return None;
        }
        let (mut at, mut last) = (k + 1, k);
        while self.punct(at, b'.') && self.is_name(at + 1) {
            last = at + 1;
            at += 2;
        }
        (!self.punct(at, b'(')).then(|| (at, Some(self.written(k, last))))
    }

    /// The alias at token `k`, with `AS` or without it, as written, and where it ends.
    pub(crate) fn alias(&self, k: usize) -> (usize, Option<String>) {
        if self.word(k, "as") {
            return if self.is_alias(k + 1) {
                (k + 2, Some(self.written(k + 1, k + 1)))
            } else {
                (k, None)
            };
        }
        if self.is_alias(k) {
            (k + 1, Some(self.written(k, k)))
        } else {
            (k, None)
        }
    }

    /// Whether the bracket at `open` holds a subquery that can read a table of the select around
    /// it: a subquery of an expression (`IN (...)`, `EXISTS (...)`, a select item), or one that
    /// follows `LATERAL` or `APPLY`. A `CTE` body, a derived table and a bracketed set operation
    /// cannot, by themselves.
    fn sees_outer_relations(&self, open: usize) -> bool {
        let mut o = open;
        while o > 0 && self.punct(o - 1, b'(') {
            o -= 1;
        }
        let Some(before) = o.checked_sub(1) else {
            return false;
        };
        if self.word(before, "as") {
            // `name AS (select ...)` of a CTE or `CREATE TABLE t AS (...)`, not `x AS (` in an item.
            return !(before > 0
                && matches!(self.toks[before - 1].kind, Kind::Word | Kind::Quoted));
        }
        !["from", "join", "union", "except", "intersect", "with"]
            .iter()
            .any(|w| self.word(before, w))
    }

    /// What the select that starts at token `at`, inside the bracket at `open`, reads from: more
    /// than one relation unless its `FROM` is exactly one relation (a name, or a subquery, with an
    /// alias at most) followed by the clause that ends it, after the `SELECT`, and not where
    /// the select around it is in scope. Whatever else follows the relation is taken as a way to
    /// read another table: a `JOIN`, a comma, `CROSS APPLY`, `LATERAL VIEW`, a Jinja call.
    fn shape(&self, at: usize, outer: bool) -> Shape {
        let end = self.toks.len();
        let mut from = None;
        for j in self.own(at + 1, end) {
            if self.depth[j] < self.depth[at]
                || self.punct(j, b')')
                || self.punct(j, b';')
                || self.word(j, "select")
                || self.word(j, "union")
                || self.word(j, "except")
                || self.word(j, "intersect")
            {
                break;
            }
            if self.word(j, "from") && !(j > 0 && self.word(j - 1, "distinct")) {
                from = Some(j);
                break;
            }
        }
        // A select with no `FROM` of its own reads its tables from somewhere it cannot see: a
        // `FROM` written before it (DuckDB, Hive's multi-insert), or none at all.
        let Some(from) = from else {
            return Shape {
                joined: true,
                ..Shape::default()
            };
        };
        let stops = |k: usize| {
            k >= end
                || self.punct(k, b')')
                || self.punct(k, b';')
                || CLAUSE.iter().any(|w| self.word(k, w))
        };
        // The names the `FROM` binds: each relation after the `FROM`, a `JOIN` or a comma.
        let mut binders = Vec::new();
        let (mut k, mut want) = (from + 1, true);
        let mut relations = 0;
        let mut after_first = None;
        while !stops(k) && !self.word(k, "select") {
            if want {
                want = false;
                if let Some((next, name)) = self.relation(k) {
                    let (next, alias) = self.alias(next);
                    binders.push(super::Binder {
                        alias,
                        relation: name,
                    });
                    relations += 1;
                    after_first.get_or_insert(next);
                    k = next;
                    continue;
                }
            }
            if self.word(k, "join") || self.punct(k, b',') {
                want = true;
                k += 1;
            } else if self.punct(k, b'(') || self.punct(k, b'[') {
                k = self.close[k] + 1;
            } else {
                k += 1;
            }
        }
        let single = relations == 1 && after_first.is_some_and(stops);
        if single && !outer {
            return Shape {
                binders,
                ..Shape::default()
            };
        }
        let from_jinja = self
            .own(from + 1, end)
            .take_while(|&j| {
                !(CLAUSE.iter().any(|w| self.word(j, w))
                    || self.word(j, "select")
                    || self.punct(j, b')')
                    || self.punct(j, b';'))
            })
            .any(|j| {
                let t = self.toks[j];
                t.kind == Kind::Jinja && self.text[t.start..].starts_with("{%")
            });
        Shape {
            joined: true,
            from_jinja,
            binders,
        }
    }

    pub(crate) fn word(&self, i: usize, keyword: &str) -> bool {
        self.toks.get(i).is_some_and(|t| {
            t.kind == Kind::Word && self.text[t.start..t.end].eq_ignore_ascii_case(keyword)
        })
    }

    pub(crate) fn punct(&self, i: usize, c: u8) -> bool {
        self.toks
            .get(i)
            .is_some_and(|t| t.kind == Kind::Punct && self.text.as_bytes()[t.start] == c)
    }

    fn line_of(&self, offset: usize) -> usize {
        line_at(&self.starts, offset)
    }

    fn site(
        &self,
        kind: SiteKind,
        clause: &'static str,
        group: usize,
        from: usize,
        to: usize,
        alias: Option<String>,
    ) -> Site {
        let select = self.select[from.saturating_sub(1).min(self.toks.len() - 1)];
        // A Jinja statement (`{% for %}`, `{% endif %}`) around the text is not part of it.
        let statement = |i: usize| {
            let t = self.toks[i];
            t.kind == Kind::Jinja && self.text[t.start..].starts_with("{%")
        };
        let (mut from, mut to) = (from, to);
        while from + 1 < to && statement(from) {
            from += 1;
        }
        while to - 1 > from && statement(to - 1) {
            to -= 1;
        }
        let (start, end) = (self.toks[from].start, self.toks[to - 1].end);
        let over = self.spent.get() > self.limit;
        let held = if over {
            String::new()
        } else {
            self.text[start..end].to_string()
        };
        self.spent.set(self.spent.get() + held.len());
        Site {
            kind,
            clause,
            group,
            select,
            joined: self.joined.get(select).is_some_and(|j| j.joined),
            from_jinja: self.joined.get(select).is_some_and(|j| j.from_jinja),
            binders: self
                .joined
                .get(select)
                .map(|j| j.binders.clone())
                .unwrap_or_default(),
            start,
            end,
            line: self.line_of(start),
            text: held,
            jinja: !over && self.toks[from..to].iter().any(|t| t.kind == Kind::Jinja),
            alias,
            scope: None,
        }
    }

    /// The conditions in the tokens `from..to`, split at the `AND`s of its own depth, except
    /// the one a `BETWEEN` owns. A clause that has an `OR` at that depth is one condition: it is
    /// not a conjunction.
    fn conjuncts(
        &self,
        clause: &'static str,
        group: usize,
        from: usize,
        to: usize,
        out: &mut Vec<Site>,
    ) {
        if from >= to {
            return;
        }
        if self.own(from, to).any(|i| self.word(i, "or")) {
            out.push(self.site(SiteKind::Conjunct, clause, group, from, to, None));
            return;
        }
        let (mut start, mut between) = (from, 0usize);
        for i in self.own(from, to) {
            if self.word(i, "between") {
                between += 1;
            } else if self.word(i, "and") {
                if between > 0 {
                    between -= 1;
                } else {
                    if i > start {
                        out.push(self.site(SiteKind::Conjunct, clause, group, start, i, None));
                    }
                    start = i + 1;
                }
            }
        }
        if to > start {
            out.push(self.site(SiteKind::Conjunct, clause, group, start, to, None));
        }
    }

    fn where_clauses(&self, groups: &mut usize, out: &mut Vec<Site>) {
        const END: [&str; 10] = [
            "group",
            "order",
            "having",
            "limit",
            "qualify",
            "window",
            "union",
            "except",
            "intersect",
            "offset",
        ];
        for i in 0..self.toks.len() {
            if !self.word(i, "where") {
                continue;
            }
            let j = self
                .own(i + 1, self.toks.len())
                .find(|&j| {
                    self.punct(j, b')')
                        || self.punct(j, b';')
                        || END.iter().any(|k| self.word(j, k))
                })
                .unwrap_or(self.toks.len());
            *groups += 1;
            self.conjuncts("where", *groups, i + 1, j, out);
        }
    }

    fn case_guards(&self, groups: &mut usize, out: &mut Vec<Site>) {
        let mut open: Vec<(usize, usize)> = Vec::new();
        for i in 0..self.toks.len() {
            if self.word(i, "when") {
                open.push((i, self.depth[i]));
            } else if self.word(i, "then")
                && let Some(&(when, d)) = open.last()
                && d == self.depth[i]
            {
                open.pop();
                *groups += 1;
                self.conjuncts("when", *groups, when + 1, i, out);
            }
        }
    }

    fn items(&self, out: &mut Vec<Site>) {
        // The items of each SELECT list, found by their `AS name`.
        let mut lists: Vec<(usize, usize)> = Vec::new(); // (depth, first token of the item)
        for i in 0..self.toks.len() {
            let d = self.depth[i];
            while lists.last().is_some_and(|&(ld, _)| ld > d) {
                lists.pop();
            }
            if self.word(i, "select") {
                let mut first = i + 1;
                if self.word(first, "distinct") {
                    first += 1;
                }
                lists.push((d, first));
            } else if self.word(i, "from") && lists.last().is_some_and(|&(ld, _)| ld == d) {
                lists.pop();
            } else if self.punct(i, b',') && lists.last().is_some_and(|&(ld, _)| ld == d) {
                if let Some(top) = lists.last_mut() {
                    top.1 = i + 1;
                }
            } else if self.word(i, "as") {
                let Some(&(ld, first)) = lists.last() else {
                    continue;
                };
                let Some(name) = self.toks.get(i + 1) else {
                    continue;
                };
                if ld != d || name.kind == Kind::Punct || first >= i {
                    continue;
                }
                let alias = self.text[name.start..name.end]
                    .trim_matches(|c| c == '"' || c == '`')
                    .to_ascii_lowercase();
                out.push(self.site(SiteKind::Item, "select", 0, first, i, Some(alias)));
            }
        }
    }
}

/// The sites in SQL text: each condition of a `WHERE` clause and of a `CASE WHEN`, and each
/// `SELECT` item that has an `AS` name, in the order they appear.
pub fn sites(text: &str) -> Vec<Site> {
    sites_within(text, &Budget::of(text.len()))
}

/// The bytes of text that the sites of one file may hold between them, and how many they hold so
/// far. Nested text is repeated in each site that holds it, so what is nested deeply would
/// otherwise cost the square of it; the budget is the file's, not each piece of it.
pub(super) struct Budget {
    spent: std::cell::Cell<usize>,
    limit: usize,
}

impl Budget {
    pub(super) fn of(len: usize) -> Self {
        Self {
            spent: std::cell::Cell::new(0),
            limit: 16 * len + 65536,
        }
    }

    pub(super) fn exceeded(&self) -> bool {
        self.spent.get() > self.limit
    }
}

/// [`sites`] for a piece of a larger file, drawing on the file's budget.
pub(super) fn sites_within(text: &str, budget: &Budget) -> Vec<Site> {
    let scan = Scan::new(text, &budget.spent, budget.limit);
    if let Some((start, end, what)) = scan.unsure {
        return vec![Site {
            kind: SiteKind::Unsafe,
            clause: "unsafe",
            group: 0,
            select: 0,
            joined: false,
            from_jinja: false,
            binders: Vec::new(),
            start,
            end,
            line: scan.line_of(start),
            text: format!("{} ({what})", &text[start..end]),
            jinja: false,
            alias: None,
            scope: None,
        }];
    }
    let mut out = Vec::new();
    let mut groups = 0;
    scan.where_clauses(&mut groups, &mut out);
    scan.case_guards(&mut groups, &mut out);
    scan.items(&mut out);
    if budget.exceeded() {
        return vec![too_deep(text.len())];
    }
    out.sort_by_key(|s| (s.start, s.end));
    out
}

/// The one site that stands for text nested so deeply that its sites would repeat it many times
/// over: the file is reported, not cut.
pub(super) fn too_deep(len: usize) -> Site {
    Site {
        kind: SiteKind::Unsafe,
        clause: "unsafe",
        group: 0,
        select: 0,
        joined: false,
        from_jinja: false,
        binders: Vec::new(),
        start: 0,
        end: len.min(1),
        line: 1,
        text: "nesting so deep that its sites would repeat the text many times over".to_string(),
        jinja: false,
        alias: None,
        scope: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn texts(text: &str, kind: SiteKind) -> Vec<String> {
        sites(text)
            .into_iter()
            .filter(|s| s.kind == kind)
            .map(|s| s.text)
            .collect()
    }

    #[test]
    fn where_clause_splits_at_and_but_not_inside_between() {
        let sql = "select 1 from t where a >= 1 and b between 2 and 3 AND c = 'x and y' order by a";
        assert_eq!(
            texts(sql, SiteKind::Conjunct),
            ["a >= 1", "b between 2 and 3", "c = 'x and y'"]
        );
    }

    #[test]
    fn a_clause_with_or_is_one_condition() {
        let sql = "select 1 from t where a = 1 and b = 2 or c = 3;";
        assert_eq!(texts(sql, SiteKind::Conjunct), ["a = 1 and b = 2 or c = 3"]);
    }

    #[test]
    fn where_inside_a_subquery_ends_at_its_closing_parenthesis() {
        let sql = "select * from (select a from t where a > 1) as s where s.a < 9";
        assert_eq!(texts(sql, SiteKind::Conjunct), ["a > 1", "s.a < 9"]);
    }

    #[test]
    fn spans_are_byte_offsets_and_keep_the_text_around_them() {
        let sql = "select 1 -- where x\nfrom t where  a >= current_date - 90  \n";
        let found = sites(sql);
        assert_eq!(found.len(), 1);
        let site = &found[0];
        assert_eq!(&sql[site.start..site.end], "a >= current_date - 90");
        assert_eq!(site.line, 2);
    }

    #[test]
    fn jinja_is_one_token_and_is_flagged() {
        let sql =
            "select 1 from {{ ref('o') }} where d >= current_date - {{ var('days') }} and x = 1";
        let found = sites(sql);
        assert_eq!(found.len(), 2);
        assert!(found[0].jinja);
        assert!(!found[1].jinja);
    }

    #[test]
    fn a_where_inside_a_string_or_comment_is_not_a_clause() {
        let sql = "select 'where a = 1' as s /* where b = 2 */ from t";
        assert!(texts(sql, SiteKind::Conjunct).is_empty());
    }

    #[test]
    fn case_guards_are_conditions() {
        let sql = "count(distinct case when ${TABLE}.d >= current_date - 90 and ${TABLE}.k = 1 then ${TABLE}.c end)";
        assert_eq!(
            texts(sql, SiteKind::Conjunct),
            ["${TABLE}.d >= current_date - 90", "${TABLE}.k = 1"]
        );
    }

    #[test]
    fn select_items_are_found_by_their_alias() {
        let sql =
            "select a, sum(case when x then 1 else 0 end) as total, cast(b as int) as bb from t";
        let items = sites(sql)
            .into_iter()
            .filter(|s| s.kind == SiteKind::Item)
            .map(|s| (s.alias.unwrap(), s.text))
            .collect::<Vec<_>>();
        assert_eq!(
            items,
            [
                (
                    "total".to_string(),
                    "sum(case when x then 1 else 0 end)".to_string()
                ),
                ("bb".to_string(), "cast(b as int)".to_string()),
            ]
        );
    }

    #[test]
    fn a_jinja_statement_around_an_item_is_not_part_of_it() {
        let sql = "select a, {% for m in ms -%} sum(x) as {{ m }}_x, {% endfor -%} sum(amount) as total {% if y %} from t";
        let item = sites(sql)
            .into_iter()
            .find(|s| s.alias.as_deref() == Some("total"))
            .unwrap();
        assert_eq!(item.text, "sum(amount)");
        assert!(!item.jinja);
    }

    #[test]
    fn cte_names_are_not_items() {
        let sql = "with c as (select 1 as one) select one as two from c";
        let aliases = sites(sql)
            .into_iter()
            .filter_map(|s| s.alias)
            .collect::<Vec<_>>();
        assert_eq!(aliases, ["one", "two"]);
    }

    #[test]
    fn a_condition_and_its_item_are_in_one_select() {
        let sql = "with c as (select count(x) as n from a where p = 1) select sum(n) as m from c where q = 2";
        let found = sites(sql);
        let of = |t: &str| found.iter().find(|s| s.text == t).unwrap().select;
        assert_eq!(of("p = 1"), of("count(x)"));
        assert_eq!(of("q = 2"), of("sum(n)"));
        assert_ne!(of("p = 1"), of("q = 2"));
    }

    #[test]
    fn text_that_dialects_read_differently_is_refused() {
        for sql in [
            r"select 1 from t where a = 'it\' and b = 1 and c = '\''",
            "select 1 from t where a = 1 # and b = 2\n and c = 3",
            "select $$ where a = 1 $$ as s from t where b = 1",
            "select $q$ ' $q$ as s from t where b = 1",
        ] {
            let found = sites(sql);
            assert_eq!(found.len(), 1, "{sql}");
            assert_eq!(found[0].kind, SiteKind::Unsafe, "{sql}");
        }
        assert!(
            sites("select 1 from t where a = 'x\\y' and b = 1")
                .iter()
                .all(|s| s.kind != SiteKind::Unsafe)
        );
    }

    #[test]
    fn a_select_that_reads_more_than_one_table_is_joined() {
        let joined = |sql: &str| {
            sites(sql)
                .into_iter()
                .find(|s| s.kind == SiteKind::Conjunct)
                .unwrap()
                .joined
        };
        for from in [
            "a o left join b c on c.id = o.id",
            "a o right join b c on c.id = o.id",
            "a o full outer join b c on c.id = o.id",
            "a o cross join b c",
            "a o, b c",
            "a o natural join b c",
            "a o join b c using (id)",
            "a o {% if x %} join b c on 1 = 1 {% endif %}",
            "(a o join b c on c.id = o.id)",
            "a o cross apply f(o.x) c",
            "a o lateral view explode(o.xs) t as x",
            "{{ source('raw', 'a') }} o {{ join_customers('o') }}",
            "a o tablesample (10 percent)",
            "f(1) o",
            "a o (x, y)",
        ] {
            assert!(
                joined(&format!("select 1 from {from} where o.x = 1")),
                "{from}"
            );
        }
        for sql in [
            "select 1 from a o where o.x = 1",
            "select 1 from (select 1 from a join b on 1 = 1) s where s.x = 1",
            "select extract(year from d) as y from a where a.x = 1",
            "select a is distinct from b as z from t where t.x = 1",
            "with c as (select 1 from a join b on 1 = 1) select 1 from c where c.x = 1",
            "select 1 from a as o where o.x = 1",
            "select 1 from raw.orders o where o.x = 1",
            "select 1 from \"raw\".\"orders\" where x = 1",
            "select 1 from {{ source('raw', 'orders') }} o where o.x = 1",
            "select 1 from (select 1 as x from a) as s where s.x = 1",
        ] {
            assert!(!joined(sql), "{sql}");
        }
    }

    #[test]
    fn a_select_whose_from_is_before_it_or_is_written_by_a_macro_is_joined() {
        let joined = |sql: &str| {
            sites(sql)
                .into_iter()
                .find(|s| s.kind == SiteKind::Conjunct)
                .unwrap()
                .joined
        };
        for sql in [
            "from a o join b c on c.id = o.id select 1 where o.x = 1",
            "from a o, b c select 1 where o.x = 1",
            "from a o select 1 where o.x = 1",
            "from a insert into t select 1 where a.x = 1",
            "select 1 from {{ orders_with_customers() }} where o.x = 1",
            "select 1 from {{ source('raw', 'a') }} {{ alias_and_join('o') }} where o.x = 1",
            "select 1 from {{ source('raw', 'a') }} {{ alias('o') }} where o.x = 1",
            "select 1 from {{ source('raw', 'a') ~ other() }} o where o.x = 1",
        ] {
            assert!(joined(sql), "{sql}");
        }
        for sql in [
            "select 1 from {{ source('raw', 'a') }} o where o.x = 1",
            "select 1 from {{ ref(\"a (b)\") }} where x = 1",
            "select 1 from {{ this }} where x = 1",
        ] {
            assert!(!joined(sql), "{sql}");
        }
    }

    #[test]
    fn a_select_that_sees_the_tables_of_the_select_around_it_is_joined() {
        let inner = |sql: &str| {
            sites(sql)
                .into_iter()
                .find(|s| s.text.starts_with("o.x"))
                .unwrap()
                .joined
        };
        for sql in [
            "select 1 from c, lateral (select sum(o.a) as e from t o where o.x = 1) x",
            "select 1 from c cross apply (select sum(o.a) as e from t o where o.x = 1) x",
            "select 1 from c where c.k in (select o.k from t o where o.x = 1)",
            "select 1 from c where exists (select 1 from t o where o.x = 1)",
            "select (select sum(o.a) from t o where o.x = 1) as e from c",
        ] {
            assert!(inner(sql), "{sql}");
        }
        for sql in [
            "with w as (select sum(o.a) as e from t o where o.x = 1) select * from w",
            "select 1 from c join (select o.k from t o where o.x = 1) x on x.k = c.k",
            "select 1 from (select o.k from t o where o.x = 1) x",
            "(select o.k from t o where o.x = 1) union (select 1 from u)",
            "create table r as (select o.k from t o where o.x = 1)",
        ] {
            assert!(!inner(sql), "{sql}");
        }
    }

    #[test]
    fn a_select_names_what_its_from_binds() {
        let binders = |sql: &str| {
            sites(sql)
                .into_iter()
                .find(|s| s.kind == SiteKind::Conjunct)
                .unwrap()
                .binders
                .into_iter()
                .map(|b| {
                    format!(
                        "{}={}",
                        b.alias.unwrap_or_default(),
                        b.relation.unwrap_or_default()
                    )
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(
            binders("select 1 from raw.orders o join raw.customers c on c.id = o.id where o.x = 1"),
            ["o=raw.orders", "c=raw.customers"]
        );
        assert_eq!(
            binders("select 1 from raw.orders where x = 1"),
            ["=raw.orders"]
        );
        assert_eq!(
            binders("select 1 from raw.\"Orders\" as \"X\", u where x = 1"),
            ["\"X\"=raw.\"Orders\"", "=u"]
        );
        assert_eq!(
            binders("select 1 from {{ source('r', 'o') }} k where k.x = 1"),
            ["k="]
        );
        assert!(binders("from a o select 1 where o.x = 1").is_empty());
    }

    #[test]
    fn a_select_nested_in_a_lateral_sees_the_outer_tables_through_what_it_holds() {
        let inner = |sql: &str| {
            sites(sql)
                .into_iter()
                .find(|s| s.text.starts_with("o.x"))
                .unwrap()
                .joined
        };
        for sql in [
            "select 1 from c, lateral (select d.e from (select sum(o.a) as e from t o where o.x = 1) d) x",
            "select 1 from c, lateral (with d as (select sum(o.a) as e from t o where o.x = 1) select d.e from d) x",
            "select (select d.e from (select sum(o.a) as e from t o where o.x = 1) d) as e from c",
        ] {
            assert!(inner(sql), "{sql}");
        }
    }

    #[test]
    fn a_jinja_statement_in_the_from_is_named_as_one() {
        let of = |sql: &str| {
            let s = sites(sql)
                .into_iter()
                .find(|s| s.kind == SiteKind::Conjunct)
                .unwrap();
            (s.joined, s.from_jinja)
        };
        assert_eq!(
            of("select 1 from a o {% if x %} join b c on 1 = 1 {% endif %} where o.x = 1"),
            (true, true)
        );
        assert_eq!(
            of("select 1 from a o {{ join_customers('o') }} where o.x = 1"),
            (true, false)
        );
        assert_eq!(of("select 1 from a o where o.x = 1"), (false, false));
    }

    #[test]
    fn text_nested_deeply_is_scanned_in_linear_time() {
        // A ratio of two sizes, so a slow build or an emulated machine does not fail it: four times
        // the nesting takes about four times as long, where a quadratic scan takes sixteen.
        let scan = |n: usize| {
            let w = format!(
                "select 1 from t where {}a = 1{}",
                "a in (select a from t where ".repeat(n),
                ")".repeat(n)
            );
            let c = format!(
                "select {}1{} as x from t",
                "case when (".repeat(n),
                ") then 1 end".repeat(n)
            );
            (0..3)
                .map(|_| {
                    let started = std::time::Instant::now();
                    for sql in [&w, &c] {
                        let found = sites(sql);
                        assert!(found.iter().any(|s| s.kind == SiteKind::Unsafe), "reported");
                    }
                    started.elapsed()
                })
                .min()
                .unwrap()
                .as_secs_f64()
        };
        let (small, large) = (scan(10_000), scan(40_000));
        assert!(large < small * 10.0, "{small} s, then {large} s");
    }

    #[test]
    fn a_select_inside_a_join_is_joined_and_the_one_around_it_is_not() {
        let sql = "select 1 from (select 1 from a join b on 1 = 1 where a.x = 1) s where s.y = 2";
        let found = sites(sql);
        let of = |t: &str| found.iter().find(|s| s.text == t).unwrap().joined;
        assert!(of("a.x = 1"));
        assert!(!of("s.y = 2"));
    }

    #[test]
    fn deeply_nested_items_are_reported_not_repeated() {
        let depth = 2000;
        let sql = format!(
            "select {}1 as x{} from t",
            "(select ".repeat(depth),
            ") as x".repeat(depth)
        );
        let found = sites(&sql);
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].kind, SiteKind::Unsafe);
    }
}

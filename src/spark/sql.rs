//! SQL text as Spark jobs and Delta Live Tables pipelines hold it: split into statements, and a
//! pipeline's own syntax (`CREATE OR REFRESH STREAMING TABLE`, `STREAM(...)`, `LIVE.`, `APPLY
//! CHANGES INTO`) rewritten into the plain statements the SQL analysis reads.

use std::collections::{HashMap, HashSet};
use std::rc::Rc;

use super::{Expectation, Feed};

/// One statement and the line it starts on.
#[derive(Debug, PartialEq, Eq, Clone)]
pub struct Piece {
    pub line: usize,
    pub text: String,
}

/// Splits `text` on `;` that is outside strings, quoted names and comments. `first_line` is the
/// line the text starts on in its file. Comments stay in the statement; a statement made only of
/// comments is dropped.
pub fn split(text: &str, first_line: usize) -> Vec<Piece> {
    let bytes = text.as_bytes();
    let mut pieces = Vec::new();
    let (mut start, mut at, mut line) = (0usize, 0usize, first_line);
    let (mut begun, mut begin_line) = (false, first_line);
    let finish = |start: usize, end: usize, begun: bool, line: usize, pieces: &mut Vec<Piece>| {
        if begun {
            pieces.push(Piece {
                line,
                text: text[start..end].trim().to_owned(),
            });
        }
    };
    while at < bytes.len() {
        let byte = bytes[at];
        match byte {
            b'\n' => {
                line += 1;
                at += 1;
            }
            b'\'' | b'"' | b'`' => {
                if !begun {
                    begun = true;
                    begin_line = line;
                }
                at += 1;
                while at < bytes.len() && bytes[at] != byte {
                    if bytes[at] == b'\\' && byte != b'`' {
                        at += 1;
                    }
                    if at < bytes.len() && bytes[at] == b'\n' {
                        line += 1;
                    }
                    at += 1;
                }
                at += 1;
            }
            b'-' if bytes.get(at + 1) == Some(&b'-') => {
                while at < bytes.len() && bytes[at] != b'\n' {
                    at += 1;
                }
            }
            b'/' if bytes.get(at + 1) == Some(&b'*') => {
                at += 2;
                while at < bytes.len() && !(bytes[at] == b'*' && bytes.get(at + 1) == Some(&b'/')) {
                    if bytes[at] == b'\n' {
                        line += 1;
                    }
                    at += 1;
                }
                at += 2;
            }
            b';' => {
                finish(start, at, begun, begin_line, &mut pieces);
                at += 1;
                start = at;
                begun = false;
            }
            b' ' | b'\t' | b'\r' => at += 1,
            _ => {
                if !begun {
                    begun = true;
                    begin_line = line;
                }
                at += 1;
            }
        }
    }
    finish(
        start,
        bytes.len().min(text.len()),
        begun,
        begin_line,
        &mut pieces,
    );
    pieces
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Kind {
    Word,
    Quoted,
    Text,
    Punct,
}

#[derive(Debug, Clone, Copy)]
struct Token {
    kind: Kind,
    start: usize,
    end: usize,
}

/// The tokens of a statement, without its comments and white space.
fn tokens(text: &str) -> Vec<Token> {
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let mut at = 0;
    while at < bytes.len() {
        let byte = bytes[at];
        match byte {
            b'-' if bytes.get(at + 1) == Some(&b'-') => {
                while at < bytes.len() && bytes[at] != b'\n' {
                    at += 1;
                }
            }
            b'/' if bytes.get(at + 1) == Some(&b'*') => {
                at += 2;
                while at < bytes.len() && !(bytes[at] == b'*' && bytes.get(at + 1) == Some(&b'/')) {
                    at += 1;
                }
                at += 2;
            }
            b'\'' | b'"' | b'`' => {
                let start = at;
                at += 1;
                while at < bytes.len() && bytes[at] != byte {
                    if bytes[at] == b'\\' && byte != b'`' {
                        at += 1;
                    }
                    at += 1;
                }
                at = (at + 1).min(bytes.len());
                let kind = if byte == b'`' {
                    Kind::Quoted
                } else {
                    Kind::Text
                };
                out.push(Token {
                    kind,
                    start,
                    end: at,
                });
            }
            b if b.is_ascii_whitespace() => at += 1,
            b if b.is_ascii_alphanumeric() || b == b'_' || b == b'$' => {
                let start = at;
                while at < bytes.len()
                    && (bytes[at].is_ascii_alphanumeric()
                        || matches!(bytes[at], b'_' | b'$' | b'.'))
                {
                    at += 1;
                }
                out.push(Token {
                    kind: Kind::Word,
                    start,
                    end: at,
                });
            }
            _ => {
                // A multi-byte character is one token, so a slice never splits it.
                let width = text[at..].chars().next().map_or(1, char::len_utf8);
                out.push(Token {
                    kind: Kind::Punct,
                    start: at,
                    end: at + width,
                });
                at += width;
            }
        }
    }
    out
}

fn word<'a>(text: &'a str, token: &Token) -> &'a str {
    &text[token.start..token.end]
}

fn is_word(text: &str, token: Option<&Token>, expected: &str) -> bool {
    token.is_some_and(|t| t.kind == Kind::Word && word(text, t).eq_ignore_ascii_case(expected))
}

fn is_punct(text: &str, token: Option<&Token>, expected: &str) -> bool {
    token.is_some_and(|t| t.kind == Kind::Punct && word(text, t) == expected)
}

/// The index of the token that closes the bracket opened at `open`.
fn closing(text: &str, tokens: &[Token], open: usize) -> Option<usize> {
    let mut depth = 0usize;
    for (i, token) in tokens.iter().enumerate().skip(open) {
        if token.kind != Kind::Punct {
            continue;
        }
        match word(text, token) {
            "(" => depth += 1,
            ")" => {
                depth = depth.checked_sub(1)?;
                if depth == 0 {
                    return Some(i);
                }
            }
            _ => {}
        }
    }
    None
}

/// `name` without the `LIVE.` that a pipeline puts before the name of a dataset in itself.
pub fn without_live(name: &str) -> &str {
    match name.get(..5) {
        Some(prefix) if prefix.eq_ignore_ascii_case("live.") => &name[5..],
        _ => name,
    }
}

/// What a pipeline statement is, read into plain SQL.
#[derive(Debug, Default, PartialEq)]
pub struct Rewritten {
    /// The statement the analysis reads, or `None` for one that declares a table and reads nothing.
    pub sql: Option<String>,
    /// The dataset the statement defines.
    pub target: Option<String>,
    pub expectations: Vec<Expectation>,
    /// A change feed's keys and sequence, which the statement does not hold.
    pub feed: Option<Feed>,
    /// Why a statement that is a pipeline's own is not read.
    pub problem: Option<String>,
}

/// Whether a statement is a pipeline's own: it starts with `CREATE` and names `REFRESH`,
/// `STREAMING`, `LIVE` or `PRIVATE` before its table, view or flow, or it is `CREATE FLOW`,
/// `APPLY CHANGES INTO` or `AUTO CDC INTO`. Comments, strings and anything later in a statement
/// do not make it one.
fn pipeline_statement(text: &str) -> bool {
    let found = tokens(text);
    let first = found.first().map(|t| word(text, t).to_ascii_uppercase());
    match first.as_deref() {
        Some("APPLY") => {
            is_word(text, found.get(1), "CHANGES") && is_word(text, found.get(2), "INTO")
        }
        Some("AUTO") => is_word(text, found.get(1), "CDC") && is_word(text, found.get(2), "INTO"),
        Some("CREATE") => {
            for token in found.iter().skip(1) {
                if token.kind != Kind::Word {
                    return false;
                }
                match word(text, token).to_ascii_uppercase().as_str() {
                    "REFRESH" | "STREAMING" | "LIVE" | "PRIVATE" | "FLOW" => return true,
                    "OR" | "REPLACE" | "TEMPORARY" | "MATERIALIZED" => {}
                    _ => return false,
                }
            }
            false
        }
        _ => false,
    }
}

/// Whether `text` holds the syntax of a pipeline.
pub fn is_pipeline(text: &str) -> bool {
    split(text, 1)
        .iter()
        .any(|piece| pipeline_statement(&piece.text))
}

/// The query of a statement with `STREAM(x)` and `STREAM x` read as `x`, and `LIVE.` left out of
/// names.
pub fn plain_query(text: &str) -> String {
    let found = tokens(text);
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut skip_close: Vec<usize> = Vec::new();
    for (i, token) in found.iter().enumerate() {
        if token.start < copied {
            continue;
        }
        if skip_close.last() == Some(&i) {
            out.push_str(&text[copied..token.start]);
            copied = token.end;
            skip_close.pop();
            continue;
        }
        if token.kind != Kind::Word {
            continue;
        }
        let name = word(text, token);
        let after_from = i
            .checked_sub(1)
            .and_then(|p| found.get(p))
            .is_some_and(|t| {
                t.kind == Kind::Word
                    && (word(text, t).eq_ignore_ascii_case("from")
                        || word(text, t).eq_ignore_ascii_case("join"))
            });
        if name.eq_ignore_ascii_case("stream") && after_from {
            let next = found.get(i + 1);
            if is_punct(text, next, "(")
                && let Some(close) = closing(text, &found, i + 1)
            {
                out.push_str(&text[copied..token.start]);
                copied = found[i + 1].end;
                skip_close.push(close);
            } else if let Some(n) = next.filter(|n| {
                (n.kind == Kind::Word && !is_keyword(word(text, n))) || n.kind == Kind::Quoted
            }) {
                out.push_str(&text[copied..token.start]);
                copied = n.start;
            }
        } else if name.len() > 5 && name[..5].eq_ignore_ascii_case("live.") {
            out.push_str(&text[copied..token.start]);
            copied = token.start + 5;
        }
    }
    out.push_str(&text[copied..]);
    out
}

/// A word that follows a table in a query and so is not the table's name.
fn is_keyword(word: &str) -> bool {
    matches!(
        word.to_ascii_uppercase().as_str(),
        "WHERE"
            | "JOIN"
            | "INNER"
            | "LEFT"
            | "RIGHT"
            | "FULL"
            | "CROSS"
            | "GROUP"
            | "ORDER"
            | "LIMIT"
            | "AS"
            | "ON"
            | "UNION"
            | "HAVING"
            | "WINDOW"
            | "LATERAL"
            | "USING"
            | "SELECT"
            | "WITH"
            | "TABLESAMPLE"
            | "NATURAL"
            | "EXCEPT"
            | "INTERSECT"
    )
}

/// A name from a token, with `LIVE.` taken off.
fn dataset(text: &str, token: &Token) -> String {
    without_live(word(text, token)).to_owned()
}

/// The expectations in the column list `(...)` of a pipeline table.
fn expectations(
    text: &str,
    found: &[Token],
    open: usize,
    close: usize,
    target: &str,
    line: usize,
) -> Vec<Expectation> {
    let mut out = Vec::new();
    let mut i = open + 1;
    while i < close {
        if is_word(text, found.get(i), "CONSTRAINT")
            && let (Some(name), true) =
                (found.get(i + 1), is_word(text, found.get(i + 2), "EXPECT"))
            && is_punct(text, found.get(i + 3), "(")
            && let Some(end) = closing(text, found, i + 3)
        {
            let condition = text[found[i + 3].end..found[end].start].trim().to_owned();
            let mut action = "warn".to_owned();
            if is_word(text, found.get(end + 1), "ON")
                && is_word(text, found.get(end + 2), "VIOLATION")
            {
                action = match found
                    .get(end + 3)
                    .map(|t| word(text, t).to_ascii_uppercase())
                {
                    Some(w) if w == "DROP" => "drop",
                    Some(w) if w == "FAIL" => "fail",
                    _ => "warn",
                }
                .to_owned();
            }
            out.push(Expectation {
                line,
                target: target.to_owned(),
                name: word(text, name).trim_matches('`').to_owned(),
                constraint: condition,
                action,
            });
            i = end;
        }
        i += 1;
    }
    out
}

/// Reads the pipeline statement `text` (which starts on `line`) as plain SQL.
pub fn rewrite(text: &str, line: usize) -> Rewritten {
    let found = tokens(text);
    let first = |n: usize| found.get(n);
    if !is_word(text, first(0), "CREATE")
        && !is_word(text, first(0), "APPLY")
        && !is_word(text, first(0), "AUTO")
    {
        return Rewritten {
            sql: Some(plain_query(text)),
            ..Rewritten::default()
        };
    }
    if is_word(text, first(0), "APPLY") || is_word(text, first(0), "AUTO") {
        return change_feed(text, &found, 0, line);
    }
    // CREATE [OR REFRESH] [TEMPORARY|PRIVATE] [STREAMING] [LIVE] (TABLE|VIEW|MATERIALIZED VIEW|FLOW)
    let mut i = 1;
    let mut pipeline = false;
    let mut kind = "";
    while let Some(token) = found.get(i) {
        let upper = word(text, token).to_ascii_uppercase();
        if token.kind != Kind::Word {
            break;
        }
        match upper.as_str() {
            "OR" | "REFRESH" | "TEMPORARY" | "PRIVATE" | "STREAMING" | "LIVE" | "MATERIALIZED" => {
                pipeline |= matches!(
                    upper.as_str(),
                    "REFRESH" | "STREAMING" | "LIVE" | "MATERIALIZED" | "PRIVATE"
                );
            }
            "REPLACE" => {}
            "TABLE" | "VIEW" | "FLOW" => {
                kind = if upper == "FLOW" {
                    "flow"
                } else if upper == "VIEW" {
                    "view"
                } else {
                    "table"
                };
                i += 1;
                break;
            }
            _ => break,
        }
        i += 1;
    }
    if kind.is_empty() {
        return Rewritten {
            sql: Some(plain_query(text)),
            ..Rewritten::default()
        };
    }
    // IF NOT EXISTS
    if is_word(text, first(i), "IF") {
        i += 3;
    }
    let Some(name) = first(i) else {
        return Rewritten::default();
    };
    let target = dataset(text, name);
    i += 1;
    if kind == "flow" {
        // CREATE FLOW f AS INSERT INTO t [BY NAME] <query>, or AS AUTO CDC INTO t ...
        while first(i).is_some() && !is_word(text, first(i), "AS") {
            i += 1;
        }
        i += 1;
        if is_word(text, first(i), "AUTO") || is_word(text, first(i), "APPLY") {
            return change_feed(text, &found, i, line);
        }
        let Some(token) = first(i) else {
            return Rewritten::default();
        };
        let body = &text[token.start..];
        let body = body.replacen("BY NAME", "", 1).replacen("by name", "", 1);
        return Rewritten {
            sql: Some(plain_query(&body)),
            target: None,
            ..Rewritten::default()
        };
    }
    let mut found_expectations = Vec::new();
    let mut view_columns: Vec<String> = Vec::new();
    if is_punct(text, first(i), "(")
        && let Some(close) = closing(text, &found, i)
    {
        let constraints = found[i..close]
            .iter()
            .any(|t| is_word(text, Some(t), "CONSTRAINT"));
        if kind == "view" && !constraints {
            // A view's list names its columns.
            view_columns = column_list(text, &found, i).0;
        } else {
            found_expectations = expectations(text, &found, i, close, &target, line);
        }
        i = close + 1;
    }
    let mut depth = 0usize;
    let mut query_at = None;
    while let Some(token) = first(i) {
        if token.kind == Kind::Punct {
            match word(text, token) {
                "(" => depth += 1,
                ")" => depth = depth.saturating_sub(1),
                _ => {}
            }
        } else if depth == 0 && is_word(text, Some(token), "AS") {
            query_at = first(i + 1).map(|t| t.start);
            break;
        }
        i += 1;
    }
    let Some(query_at) = query_at else {
        // A table declared for a flow to fill: it reads nothing.
        return Rewritten {
            sql: None,
            target: Some(target),
            expectations: found_expectations,
            ..Rewritten::default()
        };
    };
    let query = plain_query(&text[query_at..]);
    let _ = pipeline;
    let head = if kind == "view" {
        "CREATE OR REPLACE VIEW"
    } else {
        "CREATE TABLE"
    };
    // The analysis reads the names a view's list gives from a common table expression, not from
    // the list on the view itself.
    let query = if view_columns.is_empty() {
        query
    } else {
        let names = view_columns
            .iter()
            .map(|c| quote_name(c))
            .collect::<Vec<_>>()
            .join(", ");
        format!("WITH _view ({names}) AS ({query}\n) SELECT {names} FROM _view")
    };
    Rewritten {
        sql: Some(format!("{head} {target} AS {query}")),
        target: Some(target),
        expectations: found_expectations,
        ..Rewritten::default()
    }
}

/// Which of the source's columns a change feed keeps.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Columns {
    All,
    Except(Vec<String>),
    Only(Vec<String>),
}

/// The statement a change feed is: the rows of its source, the columns it keeps and, for a
/// history table, the columns that hold when a row was current. `None` where it cannot be known.
pub fn change_sql(
    target: &str,
    source: &str,
    columns: &Columns,
    scd_type: u8,
    sequence: Option<&str>,
) -> Result<String, &'static str> {
    let mut select = match columns {
        Columns::All => "*".to_owned(),
        Columns::Except(list) if list.is_empty() => "*".to_owned(),
        Columns::Except(list) => format!("* EXCEPT ({})", list.join(", ")),
        Columns::Only(list) if list.is_empty() => return Err("its column list is empty"),
        Columns::Only(list) => list.join(", "),
    };
    if scd_type == 2 {
        let Some(sequence) = sequence.filter(|s| !s.trim().is_empty()) else {
            return Err("a history table needs the column its rows are ordered by");
        };
        select.push_str(&format!(
            ", {sequence} AS __START_AT, {sequence} AS __END_AT"
        ));
    }
    Ok(format!(
        "CREATE TABLE {target} AS SELECT {select} FROM {source}"
    ))
}

/// The words that end one clause of `APPLY CHANGES INTO` and start another.
fn clause_start(text: &str, found: &[Token], at: usize) -> bool {
    let Some(token) = found.get(at) else {
        return true;
    };
    if token.kind != Kind::Word {
        return false;
    }
    matches!(
        word(text, token).to_ascii_uppercase().as_str(),
        "KEYS"
            | "SEQUENCE"
            | "COLUMNS"
            | "STORED"
            | "IGNORE"
            | "APPLY"
            | "TRACK"
            | "WHERE"
            | "FROM"
    )
}

/// The names in the parentheses at `open`, and the index of the token after them.
fn name_list(text: &str, found: &[Token], open: usize) -> Option<(Vec<String>, usize)> {
    let close = closing(text, found, open)?;
    let mut names = Vec::new();
    let mut i = open + 1;
    while i < close {
        let start = found[i].start;
        let mut end = found[i].end;
        let mut depth = 0usize;
        while i < close {
            if is_punct(text, found.get(i), "(") {
                depth += 1;
            } else if is_punct(text, found.get(i), ")") {
                depth = depth.saturating_sub(1);
            } else if depth == 0 && is_punct(text, found.get(i), ",") {
                break;
            }
            end = found[i].end;
            i += 1;
        }
        names.push(text[start..end].to_owned());
        i += 1;
    }
    Some((names, close + 1))
}

/// `APPLY CHANGES INTO t FROM s KEYS (...) SEQUENCE BY c [COLUMNS ...] [STORED AS SCD TYPE n]` or
/// `AUTO CDC INTO ...`, as the `CREATE TABLE t AS SELECT ... FROM s` it is.
fn change_feed(text: &str, found: &[Token], from: usize, line: usize) -> Rewritten {
    let mut target = None;
    let mut source = None;
    let mut keys = Vec::new();
    let mut sequence: Option<String> = None;
    let mut columns = Columns::All;
    let mut scd_type = 1u8;
    let mut i = from;
    while let Some(token) = found.get(i) {
        let upper = if token.kind == Kind::Word {
            word(text, token).to_ascii_uppercase()
        } else {
            String::new()
        };
        match upper.as_str() {
            "INTO" if target.is_none() => {
                target = found.get(i + 1).map(|t| dataset(text, t));
                i += 2;
                continue;
            }
            "FROM" if source.is_none() && is_punct(text, found.get(i + 1), "(") => {
                // A query as the source: its own select, read as one.
                let at = i + 1;
                if let Some(close) = closing(text, found, at) {
                    let inner = plain_query(&text[found[at].end..found[close].start]);
                    source = Some(format!("({}\n) AS _source", inner.trim()));
                    i = close + 1;
                    continue;
                }
            }
            "FROM" if source.is_none() => {
                let mut at = i + 1;
                if is_word(text, found.get(at), "STREAM") {
                    at += 1;
                    if is_punct(text, found.get(at), "(") {
                        at += 1;
                    }
                }
                source = found.get(at).map(|t| dataset(text, t));
                i = at + 1;
                continue;
            }
            "KEYS" if is_punct(text, found.get(i + 1), "(") => {
                if let Some((names, next)) = name_list(text, found, i + 1) {
                    keys = names;
                    i = next;
                    continue;
                }
            }
            "SEQUENCE" if is_word(text, found.get(i + 1), "BY") => {
                let start = i + 2;
                let mut end = start;
                while !clause_start(text, found, end) {
                    end += 1;
                }
                if end > start {
                    sequence = Some(text[found[start].start..found[end - 1].end].to_owned());
                }
                i = end;
                continue;
            }
            "COLUMNS" => {
                let mut at = i + 1;
                if is_punct(text, found.get(at), "*") && is_word(text, found.get(at + 1), "EXCEPT")
                {
                    at += 2;
                    if is_punct(text, found.get(at), "(")
                        && let Some((names, next)) = name_list(text, found, at)
                    {
                        columns = Columns::Except(names);
                        i = next;
                        continue;
                    }
                } else if is_punct(text, found.get(at), "*") {
                    i = at + 1;
                    continue;
                } else if is_punct(text, found.get(at), "(")
                    && let Some((names, next)) = name_list(text, found, at)
                {
                    columns = Columns::Only(names);
                    i = next;
                    continue;
                } else {
                    let mut names = Vec::new();
                    while !clause_start(text, found, at) {
                        if !is_punct(text, found.get(at), ",") {
                            names.push(word(text, &found[at]).to_owned());
                        }
                        at += 1;
                    }
                    columns = Columns::Only(names);
                    i = at;
                    continue;
                }
            }
            "STORED"
                if is_word(text, found.get(i + 1), "AS")
                    && is_word(text, found.get(i + 2), "SCD")
                    && is_word(text, found.get(i + 3), "TYPE") =>
            {
                scd_type = found
                    .get(i + 4)
                    .and_then(|t| word(text, t).parse().ok())
                    .unwrap_or(1);
            }
            _ => {}
        }
        i += 1;
    }
    let (Some(target), Some(source)) = (target, source) else {
        return Rewritten {
            problem: Some("a change feed whose target or source is not read".to_owned()),
            ..Rewritten::default()
        };
    };
    match change_sql(&target, &source, &columns, scd_type, sequence.as_deref()) {
        Ok(sql) => Rewritten {
            sql: Some(sql),
            target: Some(target.clone()),
            feed: Some(Feed {
                line,
                target,
                source,
                keys,
                sequence,
                scd_type,
            }),
            ..Rewritten::default()
        },
        Err(reason) => Rewritten {
            problem: Some(format!("a change feed into {target}: {reason}")),
            ..Rewritten::default()
        },
    }
}

/// A temporary view as `CREATE [OR REPLACE] [GLOBAL] TEMP[ORARY] VIEW name [(columns)] AS query`.
#[derive(Debug, PartialEq)]
pub struct TempView {
    /// The name, lower case, `global_temp.` first for a global view; `None` where it is not a
    /// plain one.
    pub name: Option<String>,
    pub columns: Vec<String>,
    pub query: String,
}

/// The temporary view a statement creates; `None` for any other statement.
pub fn temp_view(text: &str) -> Option<TempView> {
    let found = tokens(text);
    let mut i = 0;
    if !is_word(text, found.get(i), "CREATE") {
        return None;
    }
    i += 1;
    if is_word(text, found.get(i), "OR") && is_word(text, found.get(i + 1), "REPLACE") {
        i += 2;
    }
    let mut global = false;
    if is_word(text, found.get(i), "GLOBAL") {
        global = true;
        i += 1;
    }
    if !(is_word(text, found.get(i), "TEMP") || is_word(text, found.get(i), "TEMPORARY"))
        || !is_word(text, found.get(i + 1), "VIEW")
    {
        return None;
    }
    i += 2;
    if is_word(text, found.get(i), "IF") {
        i += 3;
    }
    let name = found
        .get(i)
        .filter(|t| t.kind == Kind::Word)
        .map(|t| word(text, t).to_owned());
    i += 1;
    let (columns, next) = column_list(text, &found, i);
    i = next;
    let mut depth = 0usize;
    while let Some(token) = found.get(i) {
        if token.kind == Kind::Punct {
            match word(text, token) {
                "(" => depth += 1,
                ")" => depth = depth.saturating_sub(1),
                _ => {}
            }
        } else if depth == 0 && is_word(text, Some(token), "AS") {
            let query = found
                .get(i + 1)
                .map(|t| text[t.start..].trim().to_owned())?;
            let plain = name
                .filter(|n| {
                    !n.contains('.') && n.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
                })
                .map(|n| {
                    let n = n.to_ascii_lowercase();
                    if global {
                        format!("global_temp.{n}")
                    } else {
                        n
                    }
                });
            return Some(TempView {
                name: plain,
                columns,
                query,
            });
        }
        i += 1;
    }
    None
}

/// A parenthesised list of names at token `at` (`(a, b COMMENT 'x')`), and the token after it.
/// No list is no names, and `at` itself.
fn column_list(text: &str, found: &[Token], at: usize) -> (Vec<String>, usize) {
    if !is_punct(text, found.get(at), "(") {
        return (Vec::new(), at);
    }
    let Some(close) = closing(text, found, at) else {
        return (Vec::new(), at);
    };
    let mut names = Vec::new();
    let mut expect_name = true;
    let mut depth = 0usize;
    for token in &found[at + 1..close] {
        if token.kind == Kind::Punct {
            match word(text, token) {
                "(" => depth += 1,
                ")" => depth = depth.saturating_sub(1),
                "," if depth == 0 => expect_name = true,
                _ => {}
            }
        } else if expect_name && depth == 0 {
            expect_name = false;
            let raw = word(text, token);
            names.push(raw.trim_matches('`').to_owned());
        }
    }
    (names, close + 1)
}

/// The most bytes of view queries one file may define, and the most views.
const MAX_VIEW_BYTES: usize = 8 << 20;
const MAX_VIEWS: usize = 5_000;
/// The longest statement, in bytes, a read of views may build.
const MAX_STATEMENT: usize = 1 << 20;

/// One definition of a temporary view. A view reads others as the definitions that stood when it
/// was made, which `deps` name by identity, so a view made again later does not change what an
/// earlier view reads.
#[derive(Debug)]
pub struct View {
    id: u64,
    /// The name of its common table expression.
    name: String,
    query: Rc<str>,
    columns: Vec<String>,
    deps: Vec<(String, u64)>,
    /// Whether the order of its columns is that of the DataFrame it came from.
    pub ordered: bool,
}

/// Why a view cannot be read into a statement.
#[derive(Debug, PartialEq, Eq)]
pub enum ViewError {
    /// A view is read whose definition is not known: made differently on two paths, made again
    /// after what reads it, or too large to keep.
    Unknown(String),
    /// What the views would add makes a statement too large.
    TooLarge,
}

/// The temporary views of one file. Each is emitted once, as a flat common table expression, in
/// the order it was defined, so what a chain of views costs is the sum of their texts and not the
/// product.
#[derive(Debug, Default)]
pub struct Views {
    map: HashMap<String, Option<Rc<View>>>,
    bytes: usize,
    next_id: u64,
    /// The tokens read and the definitions emitted, which a test of the cost counts.
    work: std::cell::Cell<usize>,
}

/// What a name stood for before a change: the view, a view that is not known, or nothing.
pub type Slot = Option<Option<Rc<View>>>;

/// The CTE name of a view: a global view's dot is not part of a name there.
fn cte_name(key: &str) -> String {
    key.replace('.', "_")
}

fn quote_name(name: &str) -> String {
    format!("`{}`", name.replace('`', "``"))
}

/// The names a statement defines as its own common table expressions: these win over a view.
fn own_ctes(text: &str, found: &[Token]) -> HashSet<String> {
    let mut out = HashSet::new();
    for (i, token) in found.iter().enumerate() {
        if token.kind != Kind::Word || i == 0 {
            continue;
        }
        let before = found.get(i - 1);
        let follows = is_word(text, before, "WITH")
            || is_word(text, before, "RECURSIVE")
            || is_punct(text, before, ",");
        if !follows {
            continue;
        }
        let mut next = i + 1;
        if is_punct(text, found.get(next), "(")
            && let Some(close) = closing(text, found, next)
        {
            next = close + 1;
        }
        if is_word(text, found.get(next), "AS") && is_punct(text, found.get(next + 1), "(") {
            out.insert(word(text, token).to_ascii_lowercase());
        }
    }
    out
}

impl View {
    pub fn id(&self) -> u64 {
        self.id
    }
}

impl Views {
    pub fn is_empty(&self) -> bool {
        self.map.is_empty()
    }

    /// The work done so far.
    pub fn work(&self) -> usize {
        self.work.get()
    }

    /// The definition of a view: `Some(None)` where the name is a view that is not known.
    pub fn get(&self, name: &str) -> Slot {
        self.map.get(&name.to_ascii_lowercase()).cloned()
    }

    /// Puts back what `get` returned before a change.
    pub fn set(&mut self, name: &str, slot: Slot) {
        let key = name.to_ascii_lowercase();
        match slot {
            Some(view) => self.map.insert(key, view),
            None => self.map.remove(&key),
        };
    }

    /// Makes a name a view that is not known, so a read of it is reported.
    pub fn forget(&mut self, name: &str) {
        self.map.insert(name.to_ascii_lowercase(), None);
    }

    /// Defines `name` as `query`, which may read the views already defined. An error is why it is
    /// not, and the name is then a view that is not known.
    pub fn define(
        &mut self,
        name: &str,
        query: &str,
        columns: Vec<String>,
        ordered: bool,
    ) -> Result<(), &'static str> {
        let key = name.to_ascii_lowercase();
        let outcome = self.make(&key, query, columns, ordered);
        if outcome.is_err() {
            self.map.insert(key, None);
        }
        outcome
    }

    fn make(
        &mut self,
        key: &str,
        query: &str,
        columns: Vec<String>,
        ordered: bool,
    ) -> Result<(), &'static str> {
        if self.bytes + query.len() > MAX_VIEW_BYTES || self.next_id as usize >= MAX_VIEWS {
            return Err("too many temporary views, or too large, to read");
        }
        let found = tokens(query);
        self.work.set(self.work.get() + found.len());
        let own = own_ctes(query, &found);
        let mut deps: Vec<(String, u64)> = Vec::new();
        let mut seen: HashSet<String> = HashSet::new();
        let mut renamed: Vec<(usize, usize, String)> = Vec::new();
        for token in &found {
            if token.kind != Kind::Word {
                continue;
            }
            let lower = word(query, token).to_ascii_lowercase();
            if own.contains(&lower) {
                continue;
            }
            if lower == key {
                return Err("a view that reads a table or view of its own name is not read");
            }
            match self.map.get(&lower) {
                Some(Some(view)) => {
                    if seen.insert(lower.clone()) {
                        deps.push((lower.clone(), view.id));
                    }
                    if lower.contains('.') {
                        renamed.push((token.start, token.end, cte_name(&lower)));
                    }
                }
                Some(None) => return Err("a temporary view over a view that is not known"),
                None => {}
            }
        }
        let mut text = String::with_capacity(query.len());
        let mut at = 0;
        for (start, end, name) in renamed {
            text.push_str(&query[at..start]);
            text.push_str(&name);
            at = end;
        }
        text.push_str(&query[at..]);
        self.bytes += text.len();
        self.next_id += 1;
        let view = View {
            id: self.next_id,
            name: cte_name(key),
            query: Rc::from(text),
            columns,
            deps,
            ordered,
        };
        self.map.insert(key.to_owned(), Some(Rc::new(view)));
        Ok(())
    }

    /// `text` with the views it reads put in front of it as common table expressions.
    pub fn apply(&self, text: &str) -> Result<String, ViewError> {
        if self.map.is_empty() {
            return Ok(text.to_owned());
        }
        let found = tokens(text);
        self.work.set(self.work.get() + found.len());
        let own = own_ctes(text, &found);
        let mut roots: Vec<Rc<View>> = Vec::new();
        let mut renamed: Vec<(usize, usize, String)> = Vec::new();
        for (i, token) in found.iter().enumerate() {
            if token.kind != Kind::Word {
                continue;
            }
            let lower = word(text, token).to_ascii_lowercase();
            if own.contains(&lower) {
                continue;
            }
            match self.map.get(&lower) {
                Some(Some(view)) => {
                    roots.push(Rc::clone(view));
                    if lower.contains('.') {
                        renamed.push((token.start, token.end, cte_name(&lower)));
                    }
                }
                Some(None) => {
                    let before = i.checked_sub(1).and_then(|p| found.get(p));
                    if is_word(text, before, "FROM") || is_word(text, before, "JOIN") {
                        return Err(ViewError::Unknown(lower));
                    }
                }
                None => {}
            }
        }
        if roots.is_empty() {
            return Ok(text.to_owned());
        }
        // The definitions each root needs, dependencies first, each once.
        let mut order: Vec<Rc<View>> = Vec::new();
        let mut visited: HashSet<u64> = HashSet::new();
        let mut total = text.len();
        for root in roots {
            if !visited.insert(root.id) {
                continue;
            }
            let mut stack: Vec<(Rc<View>, usize)> = vec![(root, 0)];
            while let Some((view, next)) = stack.pop() {
                if let Some((name, id)) = view.deps.get(next) {
                    let dep = match self.map.get(name) {
                        Some(Some(dep)) if dep.id == *id => Rc::clone(dep),
                        _ => return Err(ViewError::Unknown(name.clone())),
                    };
                    stack.push((view, next + 1));
                    if visited.insert(dep.id) {
                        stack.push((dep, 0));
                    }
                } else {
                    self.work.set(self.work.get() + 1);
                    total += view.query.len() + 64;
                    if total > MAX_STATEMENT {
                        return Err(ViewError::TooLarge);
                    }
                    order.push(view);
                }
            }
        }
        // `order` holds each view after its dependencies only if every dependency was pushed
        // first: the stack visits a dependency's subtree before its dependant is finished.
        let ctes: Vec<String> = order
            .iter()
            .map(|view| {
                let name = &view.name;
                let columns = if view.columns.is_empty() {
                    String::new()
                } else {
                    format!(
                        " ({})",
                        view.columns
                            .iter()
                            .map(|c| quote_name(c))
                            .collect::<Vec<_>>()
                            .join(", ")
                    )
                };
                format!("{name}{columns} AS ({}\n)", view.query)
            })
            .collect();
        let ctes = ctes.join(", ");
        // The query: the first SELECT, WITH, FROM or VALUES outside parentheses.
        let mut depth = 0usize;
        let mut at = None;
        for (i, token) in found.iter().enumerate() {
            if token.kind == Kind::Punct {
                match word(text, token) {
                    "(" => depth += 1,
                    ")" => depth = depth.saturating_sub(1),
                    _ => {}
                }
            } else if depth == 0
                && token.kind == Kind::Word
                && ["SELECT", "WITH", "FROM", "VALUES"]
                    .iter()
                    .any(|k| word(text, token).eq_ignore_ascii_case(k))
            {
                at = Some(i);
                break;
            }
        }
        let i = at.ok_or_else(|| ViewError::Unknown("a query".to_owned()))?;
        let token = found[i];
        let mut out = String::with_capacity(total);
        let mut copied = 0;
        let mut pending = renamed.into_iter().peekable();
        let mut push_until = |out: &mut String, copied: &mut usize, end: usize| {
            while let Some((start, stop, name)) = pending.peek().cloned() {
                if start >= end {
                    break;
                }
                out.push_str(&text[*copied..start]);
                out.push_str(&name);
                *copied = stop;
                pending.next();
            }
            if *copied < end {
                out.push_str(&text[*copied..end]);
                *copied = end;
            }
        };
        if word(text, &token).eq_ignore_ascii_case("WITH") {
            push_until(&mut out, &mut copied, token.start);
            let recursive = is_word(text, found.get(i + 1), "RECURSIVE");
            let end = if recursive {
                found[i + 1].end
            } else {
                token.end
            };
            out.push_str(&text[token.start..end]);
            copied = end;
            out.push(' ');
            out.push_str(&ctes);
            out.push(',');
            push_until(&mut out, &mut copied, text.len());
        } else {
            push_until(&mut out, &mut copied, token.start);
            out.push_str("WITH ");
            out.push_str(&ctes);
            out.push(' ');
            push_until(&mut out, &mut copied, text.len());
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn statements_split_outside_strings_and_comments() {
        let pieces = split(
            "-- first\nselect 1 as a; select ';' as b -- ; not\n;\n/* ; */ select `x;y`;\n;",
            10,
        );
        assert_eq!(
            pieces
                .iter()
                .map(|p| (p.line, p.text.as_str()))
                .collect::<Vec<_>>(),
            vec![
                (11, "-- first\nselect 1 as a"),
                (11, "select ';' as b -- ; not"),
                (13, "/* ; */ select `x;y`"),
            ]
        );
    }

    #[test]
    fn a_streaming_table_is_a_create_table_as() {
        let read = rewrite(
            "CREATE OR REFRESH STREAMING TABLE LIVE.orders_clean\n\
             (CONSTRAINT valid_id EXPECT (id IS NOT NULL) ON VIOLATION DROP ROW,\n\
              CONSTRAINT positive EXPECT (amount > 0))\n\
             COMMENT 'clean' TBLPROPERTIES ('quality' = 'silver')\n\
             AS SELECT id, amount FROM STREAM(LIVE.orders_raw)",
            3,
        );
        assert_eq!(read.target.as_deref(), Some("orders_clean"));
        assert_eq!(
            read.sql.as_deref(),
            Some("CREATE TABLE orders_clean AS SELECT id, amount FROM orders_raw")
        );
        assert_eq!(read.expectations.len(), 2);
        assert_eq!(read.expectations[0].name, "valid_id");
        assert_eq!(read.expectations[0].constraint, "id IS NOT NULL");
        assert_eq!(read.expectations[0].action, "drop");
        assert_eq!(read.expectations[1].action, "warn");
    }

    #[test]
    fn views_flows_and_change_feeds_are_read() {
        let view = rewrite("CREATE LIVE VIEW v AS SELECT a FROM STREAM raw.events", 1);
        assert_eq!(
            view.sql.as_deref(),
            Some("CREATE OR REPLACE VIEW v AS SELECT a FROM raw.events")
        );
        let declared = rewrite("CREATE OR REFRESH STREAMING TABLE t", 1);
        assert_eq!(
            (declared.sql, declared.target.as_deref()),
            (None, Some("t"))
        );
        let flow = rewrite(
            "CREATE FLOW f AS INSERT INTO t BY NAME SELECT * FROM STREAM(s)",
            1,
        );
        assert_eq!(flow.sql.as_deref(), Some("INSERT INTO t  SELECT * FROM s"));
        let apply = rewrite(
            "APPLY CHANGES INTO LIVE.target FROM STREAM(LIVE.source) KEYS (id) SEQUENCE BY ts",
            1,
        );
        assert_eq!(
            apply.sql.as_deref(),
            Some("CREATE TABLE target AS SELECT * FROM source")
        );
    }
}

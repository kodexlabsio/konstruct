//! Writing SQL text: identifiers, literals and the relations of files.

/// How a dialect quotes an identifier.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Quote {
    /// `"name"`, as the standard has it.
    Double,
    /// `` `name` ``, where a double quote starts a string.
    Backtick,
}

/// The quote the dialect (a sqlglot dialect name) uses for identifiers.
pub fn quote_style(dialect: Option<&str>) -> Quote {
    match dialect.map(str::to_ascii_lowercase).as_deref() {
        Some(
            "mysql" | "bigquery" | "spark" | "spark2" | "databricks" | "hive" | "doris"
            | "starrocks",
        ) => Quote::Backtick,
        _ => Quote::Double,
    }
}

/// Words that cannot name a column unquoted in the dialects Konstruct reads.
const RESERVED: &[&str] = &[
    "all",
    "and",
    "any",
    "as",
    "asc",
    "between",
    "by",
    "case",
    "check",
    "column",
    "constraint",
    "create",
    "cross",
    "current_date",
    "current_timestamp",
    "date",
    "datetime",
    "default",
    "delete",
    "desc",
    "distinct",
    "else",
    "end",
    "except",
    "exists",
    "false",
    "for",
    "foreign",
    "from",
    "full",
    "group",
    "having",
    "in",
    "index",
    "inner",
    "insert",
    "intersect",
    "interval",
    "into",
    "is",
    "join",
    "key",
    "left",
    "like",
    "limit",
    "natural",
    "not",
    "null",
    "offset",
    "on",
    "or",
    "order",
    "outer",
    "primary",
    "references",
    "right",
    "select",
    "set",
    "table",
    "then",
    "time",
    "timestamp",
    "to",
    "true",
    "union",
    "unique",
    "update",
    "user",
    "using",
    "values",
    "when",
    "where",
    "window",
    "with",
    "partition",
    "over",
    "qualify",
    "fetch",
    "top",
    "row",
    "rows",
    "range",
    "groups",
    "lateral",
    "ilike",
    "rlike",
    "regexp",
    "minus",
    "connect",
    "start",
    "prior",
    "level",
    "sample",
    "tablesample",
    "pivot",
    "unpivot",
    "only",
    "rollup",
    "cube",
    "grouping",
    "sets",
    "returning",
    "match",
    "some",
    "current_time",
    "current_user",
    "localtime",
    "localtimestamp",
    "unnest",
    "natural",
    "of",
    "nulls",
    "escape",
    "following",
    "preceding",
    "unbounded",
];

fn is_plain(name: &str) -> bool {
    let mut chars = name.chars();
    matches!(chars.next(), Some(c) if c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
        && !RESERVED.contains(&name.to_ascii_lowercase().as_str())
}

/// An identifier, quoted only when it has to be: a plain name is written as it is, so that a
/// dialect folds its case as it folds the warehouse's own.
pub fn ident(name: &str, quote: Quote) -> String {
    if is_plain(name) {
        return name.to_string();
    }
    quoted(name, quote)
}

/// An identifier always quoted.
pub fn quoted(name: &str, quote: Quote) -> String {
    match quote {
        Quote::Double => format!("\"{}\"", name.replace('"', "\"\"")),
        Quote::Backtick => format!("`{}`", name.replace('`', "``")),
    }
}

/// A string literal.
pub fn string(text: &str) -> String {
    format!("'{}'", text.replace('\'', "''"))
}

/// `text` as a part of a relation's key, as Konstruct's `key_part` has it: lower case, and `.`,
/// `#`, `%`, quotes and brackets written `%` and two hexadecimal digits.
pub fn key_part(text: &str) -> String {
    let mut part = String::with_capacity(text.len());
    for c in text.to_lowercase().chars() {
        if matches!(c, '.' | '#' | '%' | '"' | '`' | '[' | ']') {
            part.push_str(&format!("%{:02x}", c as u32));
        } else {
            part.push(c);
        }
    }
    part
}

/// The relation a data file is, named as Konstruct names files (`file.<format>.<path>`), written
/// as SQL with every part quoted.
pub fn file_relation(format: &str, path: &str, quote: Quote) -> String {
    let path = path.replace('\\', "/");
    format!(
        "{}.{}.{}",
        quoted("file", quote),
        quoted(&format.to_lowercase(), quote),
        quoted(&key_part(path.trim()), quote)
    )
}

/// A table written as the tool wrote it (`[dbo].[orders]`, `"S"."T"`, `s.t`) as SQL in `quote`'s
/// style, or None when it is not a plain table name (a query, a function, an expression).
pub fn table_name(text: &str, quote: Quote) -> Option<String> {
    let text = text.trim();
    if text.is_empty() || text.len() > 512 {
        return None;
    }
    let mut parts: Vec<String> = Vec::new();
    let mut chars = text.chars().peekable();
    loop {
        let mut part = String::new();
        match chars.peek().copied() {
            Some(open @ ('"' | '`' | '[')) => {
                chars.next();
                let close = if open == '[' { ']' } else { open };
                loop {
                    match chars.next() {
                        Some(c) if c == close => {
                            if chars.peek() == Some(&close) && open != '[' {
                                chars.next();
                                part.push(close);
                            } else {
                                break;
                            }
                        }
                        Some(c) => part.push(c),
                        None => return None,
                    }
                }
                if part.is_empty() {
                    return None;
                }
                parts.push(ident(&part, quote));
            }
            Some(c) if c.is_alphanumeric() || c == '_' || c == '$' || c == '#' => {
                while let Some(&c) = chars.peek() {
                    if c.is_alphanumeric() || c == '_' || c == '$' || c == '#' || c == '@' {
                        part.push(c);
                        chars.next();
                    } else {
                        break;
                    }
                }
                parts.push(ident(&part, quote));
            }
            _ => return None,
        }
        match chars.next() {
            None => break,
            Some('.') => {}
            Some(_) => return None,
        }
    }
    (parts.len() <= 4).then(|| parts.join("."))
}

/// Whether `text` is a query: it starts with `SELECT`, `WITH` or a parenthesis.
pub fn is_query(text: &str) -> bool {
    let trimmed = text.trim_start().to_ascii_lowercase();
    ["select", "with", "("].iter().any(|start| {
        trimmed.starts_with(start)
            && (*start == "("
                || trimmed[start.len()..]
                    .chars()
                    .next()
                    .is_none_or(|c| !c.is_alphanumeric() && c != '_'))
    })
}

/// Text of the user's to put inside parentheses: a line comment at its end would otherwise take the
/// closing parenthesis, and the rest of the statement, with it.
pub fn embed(text: &str) -> String {
    let last = text.lines().next_back().unwrap_or("");
    if last.contains("--") {
        format!("{text}\n")
    } else {
        text.to_string()
    }
}

/// A query ready to sit in a common table expression: without a trailing semicolon, and refused
/// (None) when it holds more than one statement.
pub fn single_query(text: &str) -> Option<String> {
    let trimmed = text.trim().trim_end_matches(';').trim();
    if trimmed.is_empty() || contains_semicolon(trimmed) {
        None
    } else {
        Some(embed(trimmed))
    }
}

/// Whether a `;` stands outside a string, a quoted identifier and a comment.
fn contains_semicolon(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'\'' | b'"' | b'`' => {
                let quote = bytes[i];
                i += 1;
                while i < bytes.len() {
                    if bytes[i] == quote {
                        if bytes.get(i + 1) == Some(&quote) {
                            i += 1;
                        } else {
                            break;
                        }
                    }
                    i += 1;
                }
            }
            b'-' if bytes.get(i + 1) == Some(&b'-') => {
                while i < bytes.len() && bytes[i] != b'\n' {
                    i += 1;
                }
            }
            b'/' if bytes.get(i + 1) == Some(&b'*') => {
                i += 2;
                while i + 1 < bytes.len() && !(bytes[i] == b'*' && bytes[i + 1] == b'/') {
                    i += 1;
                }
                i += 1;
            }
            b';' => return true,
            _ => {}
        }
        i += 1;
    }
    false
}

/// The sqlglot dialect a connection string names, when it does. Only the kind of database is
/// taken from it, from the scheme before the first colon and the values of its `Driver`,
/// `Provider` and database type keys: a data source name or a server name is whatever its owner
/// called it, and a connection string can hold a password, which is never read further.
pub fn dialect_of(connection: &str) -> Option<&'static str> {
    let lower = connection.trim().to_ascii_lowercase();
    let mut named = String::new();
    if let Some((scheme, _)) = lower.split_once(':')
        && !scheme.is_empty()
        && scheme
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_')
    {
        named.push_str(scheme);
        named.push(' ');
    }
    for part in lower.split(';') {
        if let Some((key, value)) = part.split_once('=') {
            let key = key.rsplit(':').next().unwrap_or(key).trim();
            if [
                "driver",
                "provider",
                "dbtype",
                "database type",
                "servertype",
            ]
            .contains(&key)
            {
                named.push_str(value);
                named.push(' ');
            }
        }
    }
    let lower = named;
    let has = |words: &[&str]| words.iter().any(|w| lower.contains(w));
    if has(&["snowflake"]) {
        Some("snowflake")
    } else if has(&["redshift"]) {
        Some("redshift")
    } else if has(&["bigquery"]) {
        Some("bigquery")
    } else if has(&["databricks", "simba spark", "spark"]) {
        Some("databricks")
    } else if has(&["teradata"]) {
        Some("teradata")
    } else if has(&["postgres", "psql"]) {
        Some("postgres")
    } else if has(&[
        "sql server",
        "sqlserver",
        "sqloledb",
        "msoledbsql",
        "mssql",
        "sqlncli",
        "tsql",
        "azure sql",
        "synapse",
    ]) {
        Some("tsql")
    } else if has(&["oracle", "oci:", "oci8"]) {
        Some("oracle")
    } else if has(&["mysql", "mariadb"]) {
        Some("mysql")
    } else if has(&["duckdb"]) {
        Some("duckdb")
    } else if has(&["sqlite"]) {
        Some("sqlite")
    } else if has(&["trino", "presto"]) {
        Some("trino")
    } else if has(&["hive"]) {
        Some("hive")
    } else {
        None
    }
}

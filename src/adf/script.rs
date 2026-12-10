//! The script of a Mapping Data Flow: `source(...) ~> Orders`, one statement for each stream,
//! read as text. Nothing is evaluated.

/// How many statements a script may hold; a longer one is refused.
pub const MAX_STATEMENTS: usize = 20_000;
/// The longest argument list read.
pub const MAX_ARGS: usize = 4 << 20;

/// `Inputs kind(args) ~> name`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Statement {
    pub inputs: Vec<String>,
    pub kind: String,
    pub args: String,
    /// The streams it makes: its name, or `name@a` for each of a split's.
    pub outputs: Vec<String>,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Script {
    /// The data flow's parameters and their defaults as written.
    pub parameters: Vec<(String, Option<String>)>,
    pub statements: Vec<Statement>,
}

fn is_quote(c: u8) -> bool {
    c == b'\'' || c == b'"'
}

/// The position after the quoted string that starts at `i`.
fn skip_string(b: &[u8], mut i: usize) -> usize {
    let quote = b[i];
    i += 1;
    while i < b.len() {
        match b[i] {
            b'\\' => i += 2,
            c if c == quote => return i + 1,
            _ => i += 1,
        }
    }
    b.len()
}

/// The index of the bracket that closes the one at `open`, past strings.
pub fn matching(text: &str, open: usize) -> Option<usize> {
    let b = text.as_bytes();
    let (opener, closer) = match b[open] {
        b'(' => (b'(', b')'),
        b'{' => (b'{', b'}'),
        b'[' => (b'[', b']'),
        _ => return None,
    };
    let mut depth = 0usize;
    let mut i = open;
    while i < b.len() {
        match b[i] {
            c if is_quote(c) => {
                i = skip_string(b, i);
                continue;
            }
            c if c == opener => depth += 1,
            c if c == closer => {
                depth -= 1;
                if depth == 0 {
                    return Some(i);
                }
            }
            _ => {}
        }
        i += 1;
    }
    None
}

fn skip_blank(text: &str, mut i: usize) -> usize {
    let b = text.as_bytes();
    loop {
        while i < b.len() && b[i].is_ascii_whitespace() {
            i += 1;
        }
        if text[i..].starts_with("//") {
            while i < b.len() && b[i] != b'\n' {
                i += 1;
            }
        } else {
            return i;
        }
    }
}

/// `text` split at the commas outside brackets and strings.
pub fn split_top(text: &str, separator: u8) -> Vec<&str> {
    let b = text.as_bytes();
    let mut parts = Vec::new();
    let (mut depth, mut start, mut i) = (0i32, 0usize, 0usize);
    while i < b.len() {
        match b[i] {
            c if is_quote(c) => {
                i = skip_string(b, i);
                continue;
            }
            b'(' | b'{' | b'[' => depth += 1,
            b')' | b'}' | b']' => depth -= 1,
            c if c == separator && depth == 0 => {
                parts.push(&text[start..i]);
                start = i + 1;
            }
            _ => {}
        }
        i += 1;
    }
    parts.push(&text[start..]);
    parts
        .into_iter()
        .map(str::trim)
        .filter(|p| !p.is_empty())
        .collect()
}

pub fn parse(text: &str) -> Result<Script, String> {
    let mut script = Script::default();
    let mut i = 0;
    loop {
        i = skip_blank(text, i);
        if i >= text.len() {
            return Ok(script);
        }
        if script.statements.len() >= MAX_STATEMENTS {
            return Err(format!("more than {MAX_STATEMENTS} statements"));
        }
        let rest = &text[i..];
        if let Some(after) = rest.strip_prefix("parameters") {
            let trimmed = after.trim_start();
            if trimmed.starts_with('{') {
                let open = text.len() - trimmed.len();
                let close = matching(text, open).ok_or("an unclosed parameters block")?;
                for item in split_top(&text[open + 1..close], b',') {
                    let item = item.trim();
                    let name = item.split_whitespace().next().unwrap_or("").to_string();
                    let default = item.rfind('(').and_then(|at| {
                        let end = matching(item, at)?;
                        Some(item[at + 1..end].trim().to_string())
                    });
                    if !name.is_empty() {
                        script.parameters.push((name, default));
                    }
                }
                i = close + 1;
                continue;
            }
        }
        let open = rest
            .find('(')
            .ok_or_else(|| format!("`{}` is not a statement", brief(rest)))?
            + i;
        let header = &text[i..open];
        let words: Vec<&str> = header
            .split(|c: char| c == ',' || c.is_whitespace())
            .filter(|w| !w.is_empty())
            .collect();
        let Some((kind, inputs)) = words.split_last() else {
            return Err(format!("`{}` is not a statement", brief(rest)));
        };
        let close = matching(text, open).ok_or_else(|| format!("an unclosed `{kind}(`"))?;
        if close - open > MAX_ARGS {
            return Err(format!("the arguments of `{kind}` are too long"));
        }
        let args = text[open + 1..close].to_string();
        let mut j = skip_blank(text, close + 1);
        if !text[j..].starts_with("~>") {
            return Err(format!("`{kind}(...)` is not followed by `~>`"));
        }
        j = skip_blank(text, j + 2);
        let start = j;
        let b = text.as_bytes();
        while j < b.len() && !b[j].is_ascii_whitespace() {
            if b[j] == b'(' {
                j = matching(text, j).ok_or("an unclosed split")? + 1;
            } else {
                j += 1;
            }
        }
        let name = &text[start..j];
        let outputs = match name.split_once("@(") {
            Some((base, tail)) => tail
                .trim_end_matches(')')
                .split(',')
                .map(|s| format!("{base}@{}", s.trim()))
                .collect(),
            None => vec![name.to_string()],
        };
        if outputs.iter().any(|o| o.is_empty()) {
            return Err(format!("`{kind}(...) ~>` has no name"));
        }
        script.statements.push(Statement {
            inputs: inputs.iter().map(|s| (*s).to_string()).collect(),
            kind: (*kind).to_string(),
            args,
            outputs,
        });
        i = j;
    }
}

fn brief(text: &str) -> String {
    text.chars().take(40).collect::<String>().replace('\n', " ")
}

/// One item of an argument list.
#[derive(Debug, PartialEq, Eq)]
pub enum Arg<'a> {
    /// `key: value`
    Named(&'a str, &'a str),
    /// `name = expression`
    Assign(&'a str, &'a str),
    Bare(&'a str),
}

pub fn classify(item: &str) -> Arg<'_> {
    let item = item.trim();
    let b = item.as_bytes();
    let mut i = 0;
    let mut depth = 0i32;
    while i < b.len() {
        match b[i] {
            c if is_quote(c) => {
                i = skip_string(b, i);
                continue;
            }
            b'(' | b'{' | b'[' => depth += 1,
            b')' | b'}' | b']' => depth -= 1,
            b'=' if depth == 0 => {
                let before = if i > 0 { b[i - 1] } else { b' ' };
                let after = b.get(i + 1).copied().unwrap_or(b' ');
                if !matches!(before, b'=' | b'!' | b'<' | b'>') && after != b'=' && after != b'>' {
                    return Arg::Assign(item[..i].trim(), item[i + 1..].trim());
                }
            }
            b':' if depth == 0 => {
                let key = item[..i].trim();
                if !key.is_empty() && key.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_') {
                    return Arg::Named(key, item[i + 1..].trim());
                }
            }
            _ => {}
        }
        i += 1;
    }
    Arg::Bare(item)
}

/// `name(inner)` where the call is the whole item.
pub fn call_of(item: &str) -> Option<(&str, &str)> {
    let item = item.trim();
    let open = item.find('(')?;
    let name = item[..open].trim();
    if name.is_empty() || !name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_') {
        return None;
    }
    let close = matching(item, open)?;
    (close == item.len() - 1).then(|| (name, &item[open + 1..close]))
}

/// A column name as written: a bare word or `{a name with spaces}`.
pub fn bare_name(text: &str) -> String {
    let text = text.trim();
    text.strip_prefix('{')
        .and_then(|t| t.strip_suffix('}'))
        .unwrap_or(text)
        .to_string()
}

/// A script string literal as text.
pub fn unquote(text: &str) -> Option<String> {
    let text = text.trim();
    let b = text.as_bytes();
    if b.len() >= 2 && is_quote(b[0]) && b[b.len() - 1] == b[0] {
        let inner = &text[1..text.len() - 1];
        let mut out = String::new();
        let mut chars = inner.chars();
        while let Some(c) = chars.next() {
            if c == '\\' {
                if let Some(next) = chars.next() {
                    out.push(match next {
                        'n' => '\n',
                        't' => '\t',
                        other => other,
                    });
                }
            } else {
                out.push(c);
            }
        }
        return Some(out);
    }
    None
}

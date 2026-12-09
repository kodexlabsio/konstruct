//! The tokens of an HCL text, as the regular expression of the Python reader cut them: the first
//! of newline, space, comment, heredoc, string, number, name and punctuation that matches.

use std::borrow::Cow;

use super::{Failure, MAX_DEPTH, Result, syntax};
use crate::stack::deeper;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Newline,
    /// A quoted string or a heredoc; the token holds its value.
    String,
    Number,
    Name,
    Punct,
    End,
}

/// A token is 20 bytes: a file has a token for every few bytes, so how much they weigh is most of
/// what reading one costs. Offsets and lines are 32 bits, which the size limit allows.
#[derive(Debug, Clone, Copy)]
pub struct Token {
    pub kind: Kind,
    pub start: u32,
    pub end: u32,
    /// The line the token starts on, from one. A newline inside `${...}` in a string does not
    /// count, as it did not in the reader this one follows.
    pub line: u32,
    /// Where the value of a string is in [`Tokens::values`], else [`NO_VALUE`].
    pub value: u32,
}

pub const NO_VALUE: u32 = u32::MAX;

pub struct Tokens<'a> {
    pub list: Vec<Token>,
    /// The values of the strings and heredocs, in the order they are written.
    pub values: Vec<Cow<'a, str>>,
}

fn is_name_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

fn is_name_part(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b == b'-'
}

/// The text of a quoted string from the byte after its opening quote, with `${...}` and `%{...}`
/// kept as written (`$${` is a literal `${`); returns it and the position after the closing quote.
fn string(text: &str, start: usize, line: usize, depth: usize) -> Result<(Cow<'_, str>, usize)> {
    if depth > MAX_DEPTH {
        return Err(Failure::Depth);
    }
    deeper(|| string_in(text, start, line, depth))
}

fn string_in(text: &str, start: usize, line: usize, depth: usize) -> Result<(Cow<'_, str>, usize)> {
    let bytes = text.as_bytes();
    let len = bytes.len();
    // The text is copied only when something in it is rewritten (an escape or `$${`).
    let mut owned: Option<String> = None;
    let mut copied = start;
    let mut i = start;
    while i < len {
        match bytes[i] {
            b'"' => {
                let value = match owned {
                    None => Cow::Borrowed(&text[start..i]),
                    Some(mut out) => {
                        out.push_str(&text[copied..i]);
                        Cow::Owned(out)
                    }
                };
                return Ok((value, i + 1));
            }
            b'\\' if i + 1 < len => {
                let out = owned.get_or_insert_with(String::new);
                out.push_str(&text[copied..i]);
                match bytes[i + 1] {
                    b'n' => out.push('\n'),
                    b't' => out.push('\t'),
                    b'r' => out.push('\r'),
                    // Any other character stands for itself: the next copy starts at it.
                    _ => {
                        copied = i + 1;
                        i += 2;
                        continue;
                    }
                }
                copied = i + 2;
                i += 2;
            }
            b'$' | b'%' if bytes[i + 1..].starts_with(&[bytes[i], b'{']) => {
                let out = owned.get_or_insert_with(String::new);
                out.push_str(&text[copied..i]);
                out.push(bytes[i] as char);
                out.push('{');
                copied = i + 3;
                i += 3;
            }
            b'$' | b'%' if bytes.get(i + 1) == Some(&b'{') => {
                let mut depth_of_braces = 0usize;
                let mut j = i + 1;
                while j < len {
                    match bytes[j] {
                        b'{' => depth_of_braces += 1,
                        b'}' => {
                            depth_of_braces -= 1;
                            if depth_of_braces == 0 {
                                break;
                            }
                        }
                        b'"' => {
                            let (_, after) = string(text, j + 1, line, depth + 1)?;
                            j = after;
                            continue;
                        }
                        _ => {}
                    }
                    j += 1;
                }
                i = j + 1;
            }
            b'\n' => return syntax("unterminated string", line),
            _ => i += 1,
        }
    }
    syntax("unterminated string", line)
}

/// The end of the number at `at`, if one starts there: `-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?`.
fn number(bytes: &[u8], at: usize) -> Option<usize> {
    let digits = |from: usize| {
        bytes[from.min(bytes.len())..]
            .iter()
            .take_while(|b| b.is_ascii_digit())
            .count()
    };
    let mut j = at + usize::from(bytes[at] == b'-');
    let whole = digits(j);
    if whole == 0 {
        return None;
    }
    j += whole;
    if bytes.get(j) == Some(&b'.') {
        let fraction = digits(j + 1);
        if fraction > 0 {
            j += 1 + fraction;
        }
    }
    if matches!(bytes.get(j), Some(b'e' | b'E')) {
        let sign = usize::from(matches!(bytes.get(j + 1), Some(b'+' | b'-')));
        let exponent = digits(j + 1 + sign);
        if exponent > 0 {
            j += 1 + sign + exponent;
        }
    }
    Some(j)
}

/// The end of the heredoc opener at `at` (`<<` or `<<-`, a tag, then spaces and a newline) and
/// the tag.
fn heredoc_opener(text: &str, at: usize) -> Option<(usize, &str)> {
    let bytes = text.as_bytes();
    let mut j = at + 2;
    if bytes.get(j) == Some(&b'-') {
        j += 1;
    }
    let tag_start = j;
    if !bytes.get(j).copied().is_some_and(is_name_start) {
        return None;
    }
    while bytes
        .get(j)
        .is_some_and(|b| b.is_ascii_alphanumeric() || *b == b'_')
    {
        j += 1;
    }
    let tag = &text[tag_start..j];
    while matches!(bytes.get(j), Some(b' ' | b'\t')) {
        j += 1;
    }
    (bytes.get(j) == Some(&b'\n')).then_some((j + 1, tag))
}

/// Where the line that closes a heredoc starts and ends: the first line, from `from`, that is the
/// tag with spaces and tabs around it.
fn heredoc_close(text: &str, from: usize, tag: &str) -> Option<(usize, usize)> {
    let bytes = text.as_bytes();
    let mut line_start = from;
    while line_start <= bytes.len() {
        let line_end = memchr(b'\n', &bytes[line_start..]).map_or(bytes.len(), |n| line_start + n);
        if text[line_start..line_end].trim_matches([' ', '\t']) == tag {
            return Some((line_start, line_end));
        }
        line_start = line_end + 1;
    }
    None
}

/// The end of the `/* ... */` comment at `at`, if it closes.
fn block_comment(text: &str, at: usize) -> Option<usize> {
    text[at + 2..].find("*/").map(|n| at + 2 + n + 2)
}

fn memchr(needle: u8, haystack: &[u8]) -> Option<usize> {
    haystack.iter().position(|b| *b == needle)
}

/// The length of the punctuation at `at`, if any.
fn punct(bytes: &[u8], at: usize) -> Option<usize> {
    let pair = bytes.get(at..at + 2);
    if matches!(
        pair,
        Some(b"==" | b"!=" | b"<=" | b">=" | b"&&" | b"||" | b"=>")
    ) {
        return Some(2);
    }
    if bytes[at..].starts_with(b"...") {
        return Some(3);
    }
    matches!(
        bytes[at],
        b'=' | b':'
            | b'{'
            | b'}'
            | b'['
            | b']'
            | b'('
            | b')'
            | b','
            | b'.'
            | b'?'
            | b'!'
            | b'<'
            | b'>'
            | b'+'
            | b'-'
            | b'*'
            | b'/'
            | b'%'
    )
    .then_some(1)
}

pub fn tokens(text: &str) -> Result<Tokens<'_>> {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut out: Vec<Token> = Vec::with_capacity(len / 4 + 1);
    let mut values: Vec<Cow<'_, str>> = Vec::new();
    let (mut pos, mut line) = (0usize, 1usize);
    let mut unclosed = false;
    while pos < len {
        let b = bytes[pos];
        let simple = |kind: Kind, end: usize, line: usize| Token {
            kind,
            start: pos as u32,
            end: end as u32,
            line: line as u32,
            value: NO_VALUE,
        };
        match b {
            b'\n' => {
                out.push(simple(Kind::Newline, pos + 1, line));
                line += 1;
                pos += 1;
            }
            b' ' | b'\t' | b'\r' => pos += 1,
            b'#' => pos += memchr(b'\n', &bytes[pos..]).unwrap_or(len - pos),
            b'/' if bytes.get(pos + 1) == Some(&b'/') => {
                pos += memchr(b'\n', &bytes[pos..]).unwrap_or(len - pos);
            }
            // A comment that never closes is a `/` and a `*`. No `*/` after one means none after any
            // later, so the search is made once: a text of unclosed openers costs linear time.
            b'/' if bytes.get(pos + 1) == Some(&b'*') => {
                match (!unclosed).then(|| block_comment(text, pos)).flatten() {
                    Some(end) => {
                        line += bytes[pos..end].iter().filter(|c| **c == b'\n').count();
                        pos = end;
                    }
                    None => {
                        unclosed = true;
                        out.push(simple(Kind::Punct, pos + 1, line));
                        pos += 1;
                    }
                }
            }
            b'<' if bytes.get(pos + 1) == Some(&b'<') && heredoc_opener(text, pos).is_some() => {
                let (body_start, tag) = heredoc_opener(text, pos).unwrap_or((pos, ""));
                let Some((close_start, close_end)) = heredoc_close(text, body_start, tag) else {
                    return syntax(format!("heredoc {tag} is not closed"), line);
                };
                out.push(Token {
                    kind: Kind::String,
                    start: pos as u32,
                    end: close_end as u32,
                    line: line as u32,
                    value: values.len() as u32,
                });
                values.push(Cow::Borrowed(&text[body_start..close_start]));
                line += bytes[pos..close_end]
                    .iter()
                    .filter(|c| **c == b'\n')
                    .count();
                pos = close_end;
            }
            b'"' => {
                let (value, end) = string(text, pos + 1, line, 0)?;
                out.push(Token {
                    kind: Kind::String,
                    start: pos as u32,
                    end: end as u32,
                    line: line as u32,
                    value: values.len() as u32,
                });
                values.push(value);
                pos = end;
            }
            _ => {
                let numeric = b.is_ascii_digit() || b == b'-';
                if let Some(end) = numeric.then(|| number(bytes, pos)).flatten() {
                    out.push(simple(Kind::Number, end, line));
                    pos = end;
                } else if is_name_start(b) {
                    let end = pos
                        + bytes[pos..]
                            .iter()
                            .take_while(|c| is_name_part(**c))
                            .count();
                    out.push(simple(Kind::Name, end, line));
                    pos = end;
                } else if let Some(n) = punct(bytes, pos) {
                    out.push(simple(Kind::Punct, pos + n, line));
                    pos += n;
                } else {
                    let found = text[pos..].chars().next().unwrap_or('?');
                    return syntax(
                        format!("unexpected {}", crate::yaml::repr(&found.to_string())),
                        line,
                    );
                }
            }
        }
    }
    out.push(Token {
        kind: Kind::End,
        start: len as u32,
        end: len as u32,
        line: line as u32,
        value: NO_VALUE,
    });
    Ok(Tokens { list: out, values })
}

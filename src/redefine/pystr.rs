//! The SQL in the string literals of a Python file, found with Ruff's lexer, which only cuts
//! the text into tokens: nothing is imported or run.
//!
//! A literal is searched for sites only when what is between its quotes is the SQL it holds
//! byte for byte: no `f`, `b` or `t` prefix and, unless it is raw, no backslash. Replacing text
//! between the quotes then keeps the quoting as the file has it. A literal that is not that is
//! left alone.

use ruff_python_ast::token::TokenKind;
use ruff_python_parser::{Mode, ParseOptions, parse_unchecked};
use ruff_text_size::Ranged;

use super::{Site, sql};
use crate::pysyntax::with_deep_stack;

/// The sites in the SQL of the string literals of Python source `text`.
pub fn sites(text: &str) -> Vec<Site> {
    if text.contains('\0') {
        return Vec::new();
    }
    let owned = text.to_string();
    // The parser recurses with the file's nesting, so it runs where the readers of DAG files do.
    let literals: Vec<(usize, usize)> = with_deep_stack(move |_| {
        let parsed = parse_unchecked(&owned, ParseOptions::from(Mode::Module));
        parsed
            .tokens()
            .iter()
            .filter(|t| t.kind() == TokenKind::String)
            .map(|t| (usize::from(t.range().start()), usize::from(t.range().end())))
            .collect()
    });
    let mut found = Vec::new();
    let line_starts = sql::line_starts(text);
    let budget = sql::Budget::of(text.len());
    let mut selects = 0;
    for (start, end) in literals {
        let Some(content) = content(&text[start..end]) else {
            continue;
        };
        let (offset, inner) = (
            start + content.0,
            &text[start + content.0..start + content.1],
        );
        let lines = sql::line_at(&line_starts, offset) - 1;
        let inside = sql::sites_within(inner, &budget);
        let used = inside.iter().map(|s| s.select + 1).max().unwrap_or(0);
        found.extend(
            inside
                .into_iter()
                .map(|s| s.shifted(offset, lines, selects)),
        );
        selects += used;
    }
    if budget.exceeded() {
        return vec![sql::too_deep(text.len())];
    }
    found
}

/// The offsets of what is between the quotes of a string literal, when that is exactly the
/// string's value.
fn content(literal: &str) -> Option<(usize, usize)> {
    let prefix = literal.bytes().take_while(u8::is_ascii_alphabetic).count();
    let flags = &literal[..prefix];
    if flags
        .bytes()
        .any(|b| matches!(b.to_ascii_lowercase(), b'f' | b'b' | b't'))
    {
        return None;
    }
    let raw = flags.bytes().any(|b| b.eq_ignore_ascii_case(&b'r'));
    let rest = &literal[prefix..];
    let delimiter = ["\"\"\"", "\'\'\'", "\"", "\'"]
        .into_iter()
        .find(|d| rest.starts_with(d))?;
    // A literal that is not closed (the file ends in it) has no content to speak of.
    if rest.len() < 2 * delimiter.len() || !rest.ends_with(delimiter) {
        return None;
    }
    let inner = rest.get(delimiter.len()..rest.len() - delimiter.len())?;
    if (!raw && inner.contains('\\')) || inner.contains('\r') {
        return None;
    }
    Some((
        prefix + delimiter.len(),
        prefix + rest.len() - delimiter.len(),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::redefine::SiteKind;

    #[test]
    fn a_condition_inside_a_string_is_found_at_its_offset_in_the_file() {
        let py = "x = 1\nop = Op(\n    sql='select 1 from t where d >= current_date - 90',\n)\n";
        let found = sites(py);
        assert_eq!(found.len(), 1);
        assert_eq!(&py[found[0].start..found[0].end], "d >= current_date - 90");
        assert_eq!(found[0].line, 3);
        assert_eq!(found[0].kind, SiteKind::Conjunct);
    }

    #[test]
    fn triple_quoted_strings_keep_their_lines() {
        let py = "q = \"\"\"\nselect 1\nfrom t\nwhere a = 1 and b = 2\n\"\"\"\n";
        let found = sites(py);
        assert_eq!(found.len(), 2);
        assert_eq!(&py[found[1].start..found[1].end], "b = 2");
        assert_eq!(found[1].line, 4);
    }

    #[test]
    fn an_unterminated_literal_is_left_alone_and_never_panics() {
        assert!(sites("x = 'caf\u{e9}").is_empty());
        assert!(sites("x = 'select 1 from t where a = 1").is_empty());
        assert!(sites("x = '''select 1 from t where a = 1").is_empty());
        assert!(sites("x = '\u{e9}'\ny = \"\u{e9}").is_empty());
    }

    #[test]
    fn f_strings_and_escapes_are_left_alone() {
        assert!(sites("q = f'select 1 from t where a = {x}'\n").is_empty());
        assert!(sites("q = 'select 1 from t where a = \\'x\\''\n").is_empty());
        assert_eq!(sites("q = r'select 1 from t where a = 1'\n").len(), 1);
    }
}

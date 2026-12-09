//! The reader of HCL, Terraform's configuration language, for the part resource arguments use.
//!
//! Blocks, attributes, strings, numbers, booleans, lists, objects and heredocs are read as values.
//! Anything Terraform would evaluate (a reference such as `fivetran_connector.pg.id`, a function
//! call, a conditional, a `for` expression) is kept as a [`Value::Ref`] holding its text, so
//! nothing is evaluated and an unusual expression never stops a file from being read.
//!
//! The reader is a tokenizer ([`lex`]) and a recursive-descent parser ([`parse`]), and it reads
//! as the Python reader of `konstruct.inputs.hcl` did before it, quirks included, so that a
//! Terraform file gives the same blocks, the same line numbers and the same problems.
//! `tests/golden/hcl_corpus.json` records what that reader gave for a corpus of files.
//!
//! The text is read in one pass and the tree is built before any Python object, so the
//! interpreter's lock is released while a file is read. How deep blocks and expressions may nest
//! and how large a text may be are bounded, so a hostile file costs bounded time and memory.

mod lex;
mod parse;
#[cfg(feature = "python")]
pub mod python;

/// The deepest nesting of blocks, expressions and strings inside `${...}` a file may have.
pub const MAX_DEPTH: usize = 1000;
/// The largest text, in bytes, that is read. Discovery reads no file past 2 MB; this is the
/// reader's own bound, for a caller that passes any text.
pub const MAX_BYTES: usize = 16 * 1024 * 1024;

use std::borrow::Cow;

/// What an argument holds. The text is borrowed from the file read wherever it is written as it
/// is, so that reading allocates for the collections and for a string only where it is rewritten.
#[derive(Debug, Clone, PartialEq)]
pub enum Value<'a> {
    Null,
    Bool(bool),
    Int(i64),
    /// An integer too large for 64 bits, as written, for Python to read.
    BigInt(&'a str),
    Float(f64),
    Str(Cow<'a, str>),
    List(Vec<Value<'a>>),
    /// The pairs in the order written; a later pair of the same key replaces the value of the
    /// earlier and keeps its place, as a Python dict does.
    Map(Vec<(Cow<'a, str>, Value<'a>)>),
    /// An expression kept as its text.
    Ref(&'a str),
}

/// A block such as `resource "fivetran_connector" "pg" { ... }`.
#[derive(Debug, Clone, PartialEq)]
pub struct Block<'a> {
    pub kind: Cow<'a, str>,
    pub labels: Vec<Cow<'a, str>>,
    pub line: usize,
    pub arguments: Vec<(Cow<'a, str>, Value<'a>)>,
    pub blocks: Vec<Block<'a>>,
}

/// Why a text is not read.
#[derive(Debug, Clone, PartialEq)]
pub enum Failure {
    /// Not HCL this reader understands. The message marks the names it quotes (see
    /// [`crate::yaml::repr`]) for Python to quote as `repr` does.
    Syntax { message: String, line: usize },
    /// Nested past [`MAX_DEPTH`].
    Depth,
    /// Larger than [`MAX_BYTES`].
    TooLarge,
    /// An integer of more digits than the limit Python converts one from text with.
    Digits { digits: usize, limit: usize },
}

type Result<T> = std::result::Result<T, Failure>;

fn syntax<T>(message: impl Into<String>, line: usize) -> Result<T> {
    Err(Failure::Syntax {
        message: message.into(),
        line,
    })
}

/// The top-level blocks of an HCL file. An integer of more than `max_digits` digits is refused
/// where it is read, as Python refuses to convert one, so that a file fails at the same place in
/// the text whichever of a number and a syntax error comes first.
pub fn parse(text: &str, max_digits: usize) -> Result<Vec<Block<'_>>> {
    if text.len() > MAX_BYTES {
        return Err(Failure::TooLarge);
    }
    let tokens = lex::tokens(text)?;
    parse::Parser::new(text, tokens, max_digits).file()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn only(text: &str) -> Block<'_> {
        let mut blocks = parse(text, 4300).expect("reads");
        assert_eq!(blocks.len(), 1);
        blocks.remove(0)
    }

    fn message(text: &str) -> (String, usize) {
        match parse(text, 4300) {
            Err(Failure::Syntax { message, line }) => (crate::yaml::plain(&message), line),
            other => panic!("expected a syntax failure, got {other:?}"),
        }
    }

    fn arg<'a>(block: &'a Block<'_>, name: &str) -> &'a Value<'a> {
        &block.arguments.iter().find(|(k, _)| k == name).unwrap().1
    }

    #[test]
    fn reads_blocks_labels_and_attributes() {
        let block = only("resource \"a\" \"b\" {\n  x = 1\n  y { z = true }\n}\n");
        assert_eq!(block.kind, "resource");
        assert_eq!(block.labels, ["a", "b"]);
        assert_eq!(block.line, 1);
        assert_eq!(arg(&block, "x"), &Value::Int(1));
        assert_eq!(block.blocks[0].kind, "y");
        assert_eq!(block.blocks[0].line, 3);
    }

    #[test]
    fn keeps_what_terraform_evaluates_as_text() {
        let block = only("l {\n a = var.on ? \"a\" : \"b\"\n b = [for s in x : s]\n c = 1 + 2\n}");
        assert_eq!(arg(&block, "a"), &Value::Ref("var.on ? \"a\" : \"b\""));
        assert_eq!(arg(&block, "b"), &Value::Ref("[for s in x : s]"));
        assert_eq!(arg(&block, "c"), &Value::Ref("1 + 2"));
    }

    #[test]
    fn reads_heredocs_and_escapes() {
        let block = only("l {\n h = <<-EOT\n    hi\n  EOT\n s = \"a\\\"b\\n$${x} ${v.y}\"\n}");
        assert_eq!(arg(&block, "h"), &Value::Str("    hi\n".into()));
        assert_eq!(arg(&block, "s"), &Value::Str("a\"b\n${x} ${v.y}".into()));
    }

    #[test]
    fn numbers_keep_their_kind() {
        let block = only("l { a = -1\n b = 1.5\n c = 1e3\n d = 123456789012345678901234567890 }");
        assert_eq!(arg(&block, "a"), &Value::Int(-1));
        assert_eq!(arg(&block, "b"), &Value::Float(1.5));
        assert_eq!(arg(&block, "c"), &Value::Float(1000.0));
        assert!(matches!(arg(&block, "d"), Value::BigInt(_)));
    }

    #[test]
    fn refuses_an_integer_of_too_many_digits_where_it_is_read() {
        let long = "9".repeat(5);
        let text = format!("x {{ a = {long}\n b = ) }}");
        assert_eq!(
            parse(&text, 4),
            Err(Failure::Digits {
                digits: 5,
                limit: 4
            })
        );
        assert!(matches!(parse(&text, 5), Err(Failure::Syntax { .. })));
        assert!(parse(&format!("x {{ a = {long}.5 }}"), 4).is_ok());
    }

    #[test]
    fn a_repeated_key_keeps_its_place_and_takes_the_last_value() {
        let block = only("l { a = 1\n b = 2\n a = 3 }");
        assert_eq!(block.arguments.len(), 3);
        // The Python layer folds them; the tree keeps what was written.
        assert_eq!(block.arguments[2], (Cow::Borrowed("a"), Value::Int(3)));
    }

    #[test]
    fn names_the_problem_and_its_line() {
        assert_eq!(
            message("x {\n  y = \"a\n}"),
            ("unterminated string".into(), 2)
        );
        assert_eq!(message("x = @"), ("unexpected '@'".into(), 1));
        assert_eq!(message("x {"), ("expected '}'".into(), 1));
        assert_eq!(
            message("x = <<EOT\nnever closed"),
            ("heredoc EOT is not closed".into(), 1)
        );
        assert_eq!(message("x = {a 1}").0, "expected = after 'a'");
        assert_eq!(message("= 1").0, "unexpected '='");
    }

    #[test]
    fn a_secret_is_not_named_in_a_problem() {
        assert_eq!(
            message("x { a = { \"hunter2\" } }").0,
            "expected = after a string"
        );
    }

    #[test]
    fn refuses_what_nests_too_deeply_or_is_too_large() {
        let deep = format!("x {{ y = {}{} }}", "[".repeat(5000), "]".repeat(5000));
        assert_eq!(parse(&deep, 4300), Err(Failure::Depth));
        let blocks = format!("{}{}", "x {".repeat(5000), "}".repeat(5000));
        assert_eq!(parse(&blocks, 4300), Err(Failure::Depth));
        let strings = format!("x = {}{}", "\"${".repeat(5000), "}\"".repeat(5000));
        assert_eq!(parse(&strings, 4300), Err(Failure::Depth));
        assert_eq!(
            parse(&" ".repeat(MAX_BYTES + 1), 4300),
            Err(Failure::TooLarge)
        );
    }

    #[test]
    fn a_hostile_text_costs_time_in_proportion_to_its_size() {
        // Each of these never closes. A search for the end that began again at each opener would
        // take minutes at this size.
        for unit in [
            "/* ",
            "\"${ ",
            "(",
            "[",
            "f(",
            "jsonencode(1 ",
            "x {",
            "<<A\n",
            "%{ ",
        ] {
            let text = format!("x {{ a = {}", unit.repeat(2_000_000 / unit.len()));
            let started = std::time::Instant::now();
            let _ = parse(&text, 4300);
            assert!(
                started.elapsed() < std::time::Duration::from_secs(10),
                "{unit:?} took {:?}",
                started.elapsed()
            );
        }
    }

    #[test]
    fn an_unclosed_comment_is_a_slash_and_a_star() {
        let block = only("x { a = 1 /* c\n b = 2 }");
        assert_eq!(arg(&block, "a"), &Value::Ref("1 /* c"));
    }
}

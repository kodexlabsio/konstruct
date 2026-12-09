//! The parser: blocks, attributes and expressions from the tokens, descending from the top.
//!
//! An expression that is more than a literal (an operator after it, a reference, a call, a
//! `for`) is kept as its source text: the parser skips to where it ends and nothing is evaluated.

use super::lex::{Kind, NO_VALUE, Token, Tokens};
use std::borrow::Cow;

use super::{Block, Failure, MAX_DEPTH, Result, Value, syntax};
use crate::stack::deeper;
use crate::yaml::repr;

type Arguments<'a> = Vec<(Cow<'a, str>, Value<'a>)>;

pub struct Parser<'a> {
    text: &'a str,
    tokens: Vec<Token>,
    values: Vec<Cow<'a, str>>,
    i: usize,
    depth: usize,
    max_digits: usize,
}

impl<'a> Parser<'a> {
    pub fn new(text: &'a str, tokens: Tokens<'a>, max_digits: usize) -> Self {
        Parser {
            text,
            tokens: tokens.list,
            values: tokens.values,
            i: 0,
            depth: 0,
            max_digits,
        }
    }

    /// The top-level blocks. Arguments written outside a block are read and dropped.
    pub fn file(&mut self) -> Result<Vec<Block<'a>>> {
        Ok(self.body(None)?.1)
    }

    fn nest<T>(&mut self, work: impl FnOnce(&mut Self) -> Result<T>) -> Result<T> {
        if self.depth >= MAX_DEPTH {
            return Err(Failure::Depth);
        }
        self.depth += 1;
        let out = deeper(|| work(self));
        self.depth -= 1;
        out
    }

    fn text_of(&self, at: usize) -> &'a str {
        let token = &self.tokens[at];
        &self.text[token.start as usize..token.end as usize]
    }

    fn kind(&self, at: usize) -> Kind {
        self.tokens[at].kind
    }

    fn line(&self, at: usize) -> usize {
        self.tokens[at].line as usize
    }

    /// The token as a problem names it: a string or a number by its kind alone, since a
    /// variables file holds passwords and keys and a problem is written to REPORT.md, and any
    /// other token as written.
    fn shown(&self, at: usize) -> String {
        match self.kind(at) {
            Kind::String => "a string".into(),
            Kind::Number => "a number".into(),
            Kind::End => "the end".into(),
            _ => repr(self.text_of(at)),
        }
    }

    /// A string's value, or a name as written.
    fn word(&self, at: usize) -> Cow<'a, str> {
        match self.tokens[at].value {
            NO_VALUE => Cow::Borrowed(self.text_of(at)),
            value => self.values[value as usize].clone(),
        }
    }

    /// The index of the next token, newlines passed over when `skip_newlines`.
    fn peek(&mut self, skip_newlines: bool) -> usize {
        if skip_newlines {
            while self.kind(self.i) == Kind::Newline {
                self.i += 1;
            }
        }
        self.i
    }

    /// Takes the next token. The end is never passed: whatever asks for more of it is refused.
    fn take(&mut self) -> usize {
        let at = self.i;
        if self.kind(at) != Kind::End {
            self.i += 1;
        }
        at
    }

    fn expect(&mut self, text: &str) -> Result<()> {
        let at = self.take();
        if self.text_of(at) != text {
            return syntax(
                format!("expected {}, found {}", repr(text), self.shown(at)),
                self.line(at),
            );
        }
        Ok(())
    }

    fn body(&mut self, closing: Option<&str>) -> Result<(Arguments<'a>, Vec<Block<'a>>)> {
        self.nest(|p| p.body_in(closing))
    }

    fn body_in(&mut self, closing: Option<&str>) -> Result<(Arguments<'a>, Vec<Block<'a>>)> {
        let mut arguments = Vec::new();
        let mut blocks = Vec::new();
        loop {
            let at = self.peek(true);
            let kind = self.kind(at);
            if kind == Kind::End || closing.is_some_and(|c| self.text_of(at) == c) {
                if let Some(closing) = closing {
                    if kind == Kind::End {
                        return syntax(format!("expected {}", repr(closing)), self.line(at));
                    }
                    self.take();
                }
                return Ok((arguments, blocks));
            }
            if !matches!(kind, Kind::Name | Kind::String) {
                return syntax(format!("unexpected {}", self.shown(at)), self.line(at));
            }
            self.take();
            let name = self.word(at);
            let following = self.i;
            if self.text_of(following) == "=" {
                self.take();
                arguments.push((name, self.expression(true)?));
                continue;
            }
            let mut labels = Vec::new();
            while matches!(self.kind(self.i), Kind::String | Kind::Name) {
                let label = self.take();
                labels.push(self.word(label));
            }
            self.expect("{")?;
            let (inner_arguments, inner_blocks) = self.body(Some("}"))?;
            blocks.push(Block {
                kind: name,
                labels,
                line: self.line(at),
                arguments: inner_arguments,
                blocks: inner_blocks,
            });
        }
    }

    /// One expression; an operator after a literal makes the whole expression text.
    fn expression(&mut self, stop_at_newline: bool) -> Result<Value<'a>> {
        self.nest(|p| p.expression_in(stop_at_newline))
    }

    fn expression_in(&mut self, stop_at_newline: bool) -> Result<Value<'a>> {
        let start = self.i;
        let value = self.primary()?;
        let following = self.i;
        if matches!(self.kind(following), Kind::Newline | Kind::End)
            || matches!(self.text_of(following), "," | "}" | "]" | ")")
        {
            return Ok(value);
        }
        self.skip_to_end(stop_at_newline);
        Ok(Value::Ref(self.source(start)))
    }

    /// Passes the rest of an expression: to a `,` or a closing bracket that closes nothing the
    /// expression opened, to a newline when `stop_at_newline`, or to the end.
    fn skip_to_end(&mut self, stop_at_newline: bool) {
        let mut depth = 0usize;
        loop {
            let at = self.i;
            let kind = self.kind(at);
            if kind == Kind::End {
                return;
            }
            let text = self.text_of(at);
            let closes = matches!(text, ")" | "]" | "}");
            if depth == 0 && (text == "," || closes || (kind == Kind::Newline && stop_at_newline)) {
                return;
            }
            if matches!(text, "(" | "[" | "{") {
                depth += 1;
            } else if closes {
                depth -= 1;
            }
            self.take();
        }
    }

    /// The text from token `start` to the last token taken, without the blank space around it.
    fn source(&self, start: usize) -> &'a str {
        if self.i <= start {
            return "";
        }
        let from = self.tokens[start].start as usize;
        let to = self.tokens[self.i - 1].end as usize;
        self.text[from..to].trim_matches([' ', '\t', '\r', '\n'])
    }

    fn primary(&mut self) -> Result<Value<'a>> {
        let at = self.peek(true);
        match self.kind(at) {
            Kind::String => {
                self.take();
                return Ok(Value::Str(self.word(at)));
            }
            Kind::Number => {
                self.take();
                return self.number(self.text_of(at));
            }
            _ => {}
        }
        match self.text_of(at) {
            "[" => return self.sequence(),
            "{" => return self.mapping(),
            "(" | "-" | "!" => {
                let start = self.i;
                self.take();
                self.skip_to_end(false);
                let following = self.i;
                if self.text_of(following) == ")" {
                    self.take();
                }
                return Ok(Value::Ref(self.source(start)));
            }
            _ => {}
        }
        if self.kind(at) != Kind::Name {
            return syntax(format!("unexpected {}", self.shown(at)), self.line(at));
        }
        let word = self.text_of(at);
        match word {
            "true" | "false" => {
                self.take();
                return Ok(Value::Bool(word == "true"));
            }
            "null" => {
                self.take();
                return Ok(Value::Null);
            }
            _ => {}
        }
        let start = self.i;
        self.take();
        if word == "jsonencode" && self.text_of(self.i) == "(" {
            // The value a resource encodes as JSON is still a literal worth reading.
            self.take();
            let value = self.expression(false)?;
            let closing = self.peek(true);
            if self.text_of(closing) == ")" {
                self.take();
                return Ok(value);
            }
            self.i = start + 1;
        }
        loop {
            let following = self.i;
            match self.text_of(following) {
                "." => {
                    self.take();
                    if self.kind(self.i) == Kind::End {
                        return syntax("expected a name after .", self.line(following));
                    }
                    self.take();
                }
                "[" | "(" => self.group()?,
                _ => break,
            }
        }
        Ok(Value::Ref(self.source(start)))
    }

    /// An integer, or a float when it has a fraction or an exponent.
    fn number(&self, text: &'a str) -> Result<Value<'a>> {
        if text.contains(['.', 'e', 'E']) {
            return Ok(Value::Float(text.parse().unwrap_or(f64::NAN)));
        }
        let digits = text.trim_start_matches('-').len();
        if digits > self.max_digits {
            return Err(Failure::Digits {
                digits,
                limit: self.max_digits,
            });
        }
        Ok(text
            .parse()
            .map_or_else(|_| Value::BigInt(text), Value::Int))
    }

    /// Passes a bracketed group: a call's arguments or an index.
    fn group(&mut self) -> Result<()> {
        let mut depth = 0usize;
        loop {
            let at = self.take();
            if self.kind(at) == Kind::End {
                return syntax("unclosed bracket", self.line(at));
            }
            match self.text_of(at) {
                "(" | "[" | "{" => depth += 1,
                ")" | "]" | "}" => {
                    depth -= 1;
                    if depth == 0 {
                        return Ok(());
                    }
                }
                _ => {}
            }
        }
    }

    /// A list, or a `for` expression kept as its text.
    fn sequence(&mut self) -> Result<Value<'a>> {
        let start = self.i;
        self.expect("[")?;
        let first = self.peek(true);
        if self.text_of(first) == "for" {
            self.i = start;
            self.group()?;
            return Ok(Value::Ref(self.source(start)));
        }
        let mut items = Vec::new();
        loop {
            let at = self.peek(true);
            if self.text_of(at) == "]" {
                self.take();
                return Ok(Value::List(items));
            }
            items.push(self.expression(false)?);
            let separator = self.peek(true);
            match self.text_of(separator) {
                "," => {
                    self.take();
                }
                "]" => {}
                _ => {
                    return syntax(
                        format!("expected , or ] in a list, found {}", self.shown(separator)),
                        self.line(separator),
                    );
                }
            }
        }
    }

    /// An object, or a `for` expression kept as its text.
    fn mapping(&mut self) -> Result<Value<'a>> {
        let start = self.i;
        self.expect("{")?;
        let first = self.peek(true);
        if self.text_of(first) == "for" {
            self.i = start;
            self.group()?;
            return Ok(Value::Ref(self.source(start)));
        }
        let mut items = Vec::new();
        loop {
            let at = self.peek(true);
            if self.text_of(at) == "}" {
                self.take();
                return Ok(Value::Map(items));
            }
            let key = match self.kind(at) {
                Kind::String | Kind::Name | Kind::Number => self.word(at),
                _ => {
                    return syntax(
                        format!("unexpected {} as an object key", self.shown(at)),
                        self.line(at),
                    );
                }
            };
            self.take();
            let separator = self.take();
            if !matches!(self.text_of(separator), "=" | ":") {
                return syntax(
                    format!("expected = after {}", self.shown(at)),
                    self.line(separator),
                );
            }
            items.push((key, self.expression(true)?));
            let following = self.i;
            if self.text_of(following) == "," {
                self.take();
            }
        }
    }
}

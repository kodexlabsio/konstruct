//! References to computed results in an answer: `{{r3.revenue}}`, `{{r1.total - r2.total}}`,
//! `{{(r1.total - r2.total) / r2.total | percent:1}}`. Each is read, evaluated over the values
//! Konstruct computed and written in the format asked for, so the number a reader sees is the one
//! Konstruct computed, whatever the model would have written.

use std::collections::HashMap;

/// An arithmetic expression over results. It has no literal numbers: a constant would let a
/// number the model chose into the answer, so only results, `+`, `-`, `*`, `/`, `abs` and
/// parentheses are read.
#[derive(Clone, Debug, PartialEq)]
pub enum Expr {
    Key(String),
    Neg(Box<Expr>),
    Abs(Box<Expr>),
    Binary(char, Box<Expr>, Box<Expr>),
}

/// How a value is written.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Format {
    /// Whole numbers as they are, others to two decimal places, with thousands separators.
    Auto,
    /// Exactly this many decimal places.
    Number(u8),
    /// The value times 100, with a percent sign.
    Percent(u8),
    /// With a k, m or bn suffix.
    Compact(u8),
}

/// A reference as read.
#[derive(Clone, Debug, PartialEq)]
pub struct Reference {
    pub expr: Expr,
    pub format: Format,
}

/// The most decimal places a format may ask for.
pub const MAX_DECIMALS: u8 = 6;
/// How deep parentheses and signs may nest in one reference.
const MAX_DEPTH: usize = 32;
/// The most values one reference may name: the expression is evaluated, written back and dropped
/// by recursion, which this bounds with [`MAX_DEPTH`].
pub const MAX_OPERANDS: usize = 64;
/// The longest reference read, in characters.
pub const MAX_SOURCE: usize = 1_000;

struct Parser {
    chars: Vec<char>,
    at: usize,
    depth: usize,
    operands: usize,
}

impl Parser {
    fn skip(&mut self) {
        while self.chars.get(self.at).is_some_and(|c| c.is_whitespace()) {
            self.at += 1;
        }
    }

    fn peek(&mut self) -> Option<char> {
        self.skip();
        self.chars.get(self.at).copied()
    }

    fn expr(&mut self) -> Result<Expr, String> {
        let mut left = self.term()?;
        while let Some(op @ ('+' | '-')) = self.peek() {
            self.at += 1;
            let right = self.term()?;
            left = Expr::Binary(op, Box::new(left), Box::new(right));
        }
        Ok(left)
    }

    fn term(&mut self) -> Result<Expr, String> {
        let mut left = self.factor()?;
        while let Some(op @ ('*' | '/')) = self.peek() {
            self.at += 1;
            let right = self.factor()?;
            left = Expr::Binary(op, Box::new(left), Box::new(right));
        }
        Ok(left)
    }

    fn factor(&mut self) -> Result<Expr, String> {
        self.depth += 1;
        if self.depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        let found = match self.peek() {
            Some('-') => {
                self.at += 1;
                Ok(Expr::Neg(Box::new(self.factor()?)))
            }
            Some('(') => {
                self.at += 1;
                let inner = self.expr()?;
                if self.peek() != Some(')') {
                    return Err("a parenthesis is not closed".to_string());
                }
                self.at += 1;
                Ok(inner)
            }
            Some(c) if c.is_ascii_digit() || c == '.' => Err(
                "it holds a number written by hand; a reference names results only (r1.total), \
                 and arithmetic is over results"
                    .to_string(),
            ),
            Some(c) if c.is_alphabetic() || c == '_' => {
                let key = self.key();
                if key == "abs" && self.peek() == Some('(') {
                    self.at += 1;
                    let inner = self.expr()?;
                    if self.peek() != Some(')') {
                        return Err("a parenthesis is not closed".to_string());
                    }
                    self.at += 1;
                    Ok(Expr::Abs(Box::new(inner)))
                } else {
                    self.operands += 1;
                    if self.operands > MAX_OPERANDS {
                        return Err(format!("it names more than {MAX_OPERANDS} values"));
                    }
                    Ok(Expr::Key(key))
                }
            }
            Some(c) => Err(format!("{c:?} is not part of a reference")),
            None => Err("it ends too soon".to_string()),
        };
        self.depth -= 1;
        found
    }

    /// `r3`, `r3.revenue`, `r3.revenue[2]`.
    fn key(&mut self) -> String {
        let mut key = String::new();
        while let Some(&c) = self.chars.get(self.at) {
            if c.is_alphanumeric() || matches!(c, '_' | '.' | '$') {
                key.push(c);
                self.at += 1;
            } else if c == '[' {
                let start = self.at;
                let mut end = start + 1;
                while self.chars.get(end).is_some_and(char::is_ascii_digit) {
                    end += 1;
                }
                if end > start + 1 && self.chars.get(end) == Some(&']') {
                    key.extend(&self.chars[start..=end]);
                    self.at = end + 1;
                } else {
                    break;
                }
            } else {
                break;
            }
        }
        key.to_lowercase()
    }
}

fn decimals(text: &str, default: u8) -> Result<u8, String> {
    if text.is_empty() {
        return Ok(default);
    }
    match text.parse::<u8>() {
        Ok(d) if d <= MAX_DECIMALS => Ok(d),
        _ => Err(format!(
            "{text:?} is not a number of decimal places from 0 to {MAX_DECIMALS}"
        )),
    }
}

/// Reads the inside of `{{ ... }}`.
pub fn parse(inside: &str) -> Result<Reference, String> {
    if inside.chars().count() > MAX_SOURCE {
        return Err(format!("it is longer than {MAX_SOURCE} characters"));
    }
    let (body, format) = match inside.rsplit_once('|') {
        Some((body, format)) => (body, format.trim()),
        None => (inside, ""),
    };
    let format = if format.is_empty() {
        Format::Auto
    } else {
        let (name, places) = format.split_once(':').unwrap_or((format, ""));
        match name.trim() {
            "number" => Format::Number(decimals(places.trim(), 2)?),
            "int" | "integer" => Format::Number(0),
            "percent" | "pct" => Format::Percent(decimals(places.trim(), 1)?),
            "compact" => Format::Compact(decimals(places.trim(), 1)?),
            other => {
                return Err(format!(
                    "{other:?} is not a format: use number, int, percent or compact, with :decimals"
                ));
            }
        }
    };
    let mut parser = Parser {
        chars: body.chars().collect(),
        at: 0,
        depth: 0,
        operands: 0,
    };
    let expr = parser.expr()?;
    if let Some(c) = parser.peek() {
        return Err(format!("{c:?} is not part of a reference"));
    }
    Ok(Reference { expr, format })
}

/// The value of `expr` over `values`, and the keys it read.
pub fn evaluate(
    expr: &Expr,
    values: &HashMap<String, f64>,
    keys: &mut Vec<String>,
) -> Result<f64, String> {
    Ok(match expr {
        Expr::Key(key) => {
            let value = values.get(key).ok_or_else(|| {
                format!("{key} is no value of a result Konstruct computed in this conversation")
            })?;
            if !keys.contains(key) {
                keys.push(key.clone());
            }
            *value
        }
        Expr::Neg(inner) => -evaluate(inner, values, keys)?,
        Expr::Abs(inner) => evaluate(inner, values, keys)?.abs(),
        Expr::Binary(op, left, right) => {
            let a = evaluate(left, values, keys)?;
            let b = evaluate(right, values, keys)?;
            match op {
                '+' => a + b,
                '-' => a - b,
                '*' => a * b,
                _ => {
                    if b == 0.0 {
                        return Err("it divides by zero".to_string());
                    }
                    a / b
                }
            }
        }
    })
}

/// The expression written back, for a receipt.
pub fn show(expr: &Expr) -> String {
    match expr {
        Expr::Key(key) => key.clone(),
        Expr::Neg(inner) => format!("-{}", show(inner)),
        Expr::Abs(inner) => format!("abs({})", show(inner)),
        Expr::Binary(op, left, right) => {
            let wrap = |e: &Expr| match e {
                Expr::Binary(..) => format!("({})", show(e)),
                _ => show(e),
            };
            format!("{} {op} {}", wrap(left), wrap(right))
        }
    }
}

/// `digits` with a comma between each group of three.
fn grouped(digits: &str) -> String {
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// `value` to `places` decimal places, with thousands separators.
pub fn fixed(value: f64, places: u8) -> String {
    // Halves round away from zero, as a reader rounds a decimal: 23.45 to one place is 23.5,
    // though its nearest binary value is a little below 23.45. The nudge is far below the
    // precision of any value a warehouse returns.
    let scale = 10f64.powi(i32::from(places));
    let scaled = value.abs() * scale;
    let rounded = (scaled + 1e-9 * scaled.max(1.0)).round() / scale;
    let text = format!("{:.*}", usize::from(places), rounded);
    let (whole, fraction) = text.split_once('.').unwrap_or((&text, ""));
    let mut out = String::new();
    // A value that rounds to zero is written without a sign.
    if value < 0.0 && text.chars().any(|c| matches!(c, '1'..='9')) {
        out.push('-');
    }
    out.push_str(&grouped(whole));
    if !fraction.is_empty() {
        out.push('.');
        out.push_str(fraction);
    }
    out
}

/// `value` written in `format`.
pub fn render(value: f64, format: Format) -> String {
    if !value.is_finite() {
        return "not a number".to_string();
    }
    match format {
        Format::Auto => {
            if value.fract() == 0.0 && value.abs() < 1e15 {
                fixed(value, 0)
            } else if value.abs() >= 0.01 {
                fixed(value, 2)
            } else {
                // A small fraction keeps three significant digits rather than rounding to 0.00.
                let places = (-value.abs().log10().floor()) as i32 + 2;
                fixed(value, places.clamp(0, i32::from(MAX_DECIMALS) + 4) as u8)
            }
        }
        Format::Number(places) => fixed(value, places),
        Format::Percent(places) => format!("{}%", fixed(value * 100.0, places)),
        Format::Compact(places) => {
            let magnitude = value.abs();
            let (scale, suffix) = if magnitude >= 1e12 {
                (1e12, "tn")
            } else if magnitude >= 1e9 {
                (1e9, "bn")
            } else if magnitude >= 1e6 {
                (1e6, "m")
            } else if magnitude >= 1e3 {
                (1e3, "k")
            } else {
                (1.0, "")
            };
            format!("{}{suffix}", fixed(value / scale, places))
        }
    }
}

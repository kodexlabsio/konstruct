//! The small SQL expression language a proof states its formula in: what an auditor recomputes
//! one opened row's share and filters with, and what turns the root's partial aggregates into
//! the result.
//!
//! It is the part of SQL that business formulas are made of: arithmetic, comparison, AND, OR,
//! NOT, IS NULL, IN, BETWEEN, CASE, COALESCE, NULLIF and ABS, over columns written
//! `table.column` and the aggregates of the result written `$0`, `$1`. Anything else does not
//! parse, and a proof whose formula does not parse offers no recomputation (it is still checked
//! as a sum tree). It is evaluated exactly, in decimal, with SQL's three-valued logic.

use std::cmp::Ordering;

use super::Error;
use super::value::{Dec, SourceRow, Value};

#[derive(Clone, Debug, PartialEq)]
enum Token {
    Number(String),
    Text(String),
    Word(String),
    Quoted(String),
    Aggregate(usize),
    Symbol(&'static str),
}

const SYMBOLS: [&str; 16] = [
    "<>", "!=", "<=", ">=", "(", ")", ",", ".", "+", "-", "*", "/", "%", "=", "<", ">",
];

fn tokenize(text: &str) -> Result<Vec<Token>, Error> {
    let bytes = text.as_bytes();
    let mut tokens = Vec::new();
    let mut at = 0;
    while at < bytes.len() {
        let byte = bytes[at];
        if byte.is_ascii_whitespace() {
            at += 1;
        } else if byte == b'\'' {
            let mut out = String::new();
            at += 1;
            loop {
                let rest = &text[at..];
                let end = rest
                    .find('\'')
                    .ok_or_else(|| Error::new("an unterminated string"))?;
                out.push_str(&rest[..end]);
                at += end + 1;
                if bytes.get(at) == Some(&b'\'') {
                    out.push('\'');
                    at += 1;
                } else {
                    break;
                }
            }
            tokens.push(Token::Text(out));
        } else if byte == b'"' || byte == b'`' {
            let rest = &text[at + 1..];
            let end = rest
                .find(byte as char)
                .ok_or_else(|| Error::new("an unterminated quoted name"))?;
            tokens.push(Token::Quoted(rest[..end].to_string()));
            at += end + 2;
        } else if byte == b'$' {
            let digits: String = text[at + 1..]
                .chars()
                .take_while(char::is_ascii_digit)
                .collect();
            let n = digits
                .parse()
                .map_err(|_| Error::new("an aggregate is written $0, $1"))?;
            tokens.push(Token::Aggregate(n));
            at += 1 + digits.len();
        } else if byte.is_ascii_digit()
            || (byte == b'.' && bytes.get(at + 1).is_some_and(u8::is_ascii_digit))
        {
            let start = at;
            while at < bytes.len() && (bytes[at].is_ascii_digit() || bytes[at] == b'.') {
                at += 1;
            }
            if at < bytes.len() && (bytes[at] | 0x20) == b'e' {
                let mut probe = at + 1;
                if matches!(bytes.get(probe), Some(b'+' | b'-')) {
                    probe += 1;
                }
                if bytes.get(probe).is_some_and(u8::is_ascii_digit) {
                    at = probe;
                    while at < bytes.len() && bytes[at].is_ascii_digit() {
                        at += 1;
                    }
                }
            }
            tokens.push(Token::Number(text[start..at].to_string()));
        } else if byte.is_ascii_alphabetic() || byte == b'_' {
            let start = at;
            while at < bytes.len() && (bytes[at].is_ascii_alphanumeric() || bytes[at] == b'_') {
                at += 1;
            }
            tokens.push(Token::Word(text[start..at].to_string()));
        } else if let Some(symbol) = SYMBOLS.iter().find(|s| text[at..].starts_with(**s)) {
            tokens.push(Token::Symbol(symbol));
            at += symbol.len();
        } else {
            return Err(Error::new(format!(
                "cannot read '{}' in the expression",
                text[at..].chars().next().unwrap_or('?')
            )));
        }
    }
    Ok(tokens)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Op {
    Add,
    Sub,
    Mul,
    Div,
    Rem,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
}

#[derive(Clone, Debug)]
pub enum Expr {
    Lit(Value),
    Column(Vec<String>),
    Aggregate(usize),
    Neg(Box<Expr>),
    Binary(Op, Box<Expr>, Box<Expr>),
    Not(Box<Expr>),
    And(Box<Expr>, Box<Expr>),
    Or(Box<Expr>, Box<Expr>),
    IsNull(Box<Expr>, bool),
    In(Box<Expr>, Vec<Expr>, bool),
    Between(Box<Expr>, Box<Expr>, Box<Expr>, bool),
    Case(Vec<(Expr, Expr)>, Option<Box<Expr>>),
    Function(&'static str, Vec<Expr>),
    Cast(Box<Expr>, Cast),
}

/// A chain of operators makes a tree as deep as the formula is long, and the drop the compiler
/// writes would descend it on the caller's stack, which a long chain overflows where frames are
/// large. The children are moved onto a list on the heap and dropped from there, one level at a
/// time.
impl Drop for Expr {
    fn drop(&mut self) {
        let mut pending = Vec::new();
        self.release(&mut pending);
        while let Some(mut child) = pending.pop() {
            child.release(&mut pending);
        }
    }
}

impl Expr {
    /// Moves the children out onto `pending`, leaving a literal in each place.
    fn release(&mut self, pending: &mut Vec<Expr>) {
        fn take(child: &mut Expr, pending: &mut Vec<Expr>) {
            pending.push(std::mem::replace(child, Expr::Lit(Value::Null)));
        }
        match self {
            Expr::Lit(_) | Expr::Column(_) | Expr::Aggregate(_) => {}
            Expr::Neg(a) | Expr::Not(a) | Expr::IsNull(a, _) | Expr::Cast(a, _) => take(a, pending),
            Expr::Binary(_, a, b) | Expr::And(a, b) | Expr::Or(a, b) => {
                take(a, pending);
                take(b, pending);
            }
            Expr::In(a, items, _) => {
                take(a, pending);
                pending.append(items);
            }
            Expr::Between(a, b, c, _) => {
                take(a, pending);
                take(b, pending);
                take(c, pending);
            }
            Expr::Case(ifs, default) => {
                for (c, r) in ifs.drain(..) {
                    pending.push(c);
                    pending.push(r);
                }
                if let Some(d) = default {
                    take(d, pending);
                }
            }
            Expr::Function(_, args) => pending.append(args),
        }
    }
}

/// What a CAST makes of a value: the types a business formula casts to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Cast {
    /// A decimal rounded to this many places, or left as it is without a scale.
    Decimal(Option<u32>),
    Integer,
    Double,
    Text,
}

const MAX_DEPTH: usize = 64;
/// The longest expression read, in bytes and in tokens. A chain of operators makes a tree as deep
/// as it is long, so the tokens bound the nodes and the depth of what evaluation descends.
const MAX_TEXT: usize = 64 * 1024;
const MAX_TOKENS: usize = 4096;

struct Parser {
    tokens: Vec<Token>,
    at: usize,
    depth: usize,
}

impl Parser {
    fn peek(&self) -> Option<&Token> {
        self.tokens.get(self.at)
    }

    fn word(&self, keyword: &str) -> bool {
        matches!(self.peek(), Some(Token::Word(w)) if w.eq_ignore_ascii_case(keyword))
    }

    fn take_word(&mut self, keyword: &str) -> bool {
        let found = self.word(keyword);
        if found {
            self.at += 1;
        }
        found
    }

    fn symbol(&mut self, symbol: &str) -> bool {
        let found = matches!(self.peek(), Some(Token::Symbol(s)) if *s == symbol);
        if found {
            self.at += 1;
        }
        found
    }

    fn expect(&mut self, symbol: &str) -> Result<(), Error> {
        if self.symbol(symbol) {
            Ok(())
        } else {
            Err(Error::new(format!("expected '{symbol}' in the expression")))
        }
    }

    fn enter(&mut self) -> Result<(), Error> {
        self.depth += 1;
        if self.depth > MAX_DEPTH {
            return Err(Error::new("the expression nests too deeply"));
        }
        Ok(())
    }

    fn or(&mut self) -> Result<Expr, Error> {
        self.enter()?;
        let mut left = self.and()?;
        while self.take_word("OR") {
            left = Expr::Or(Box::new(left), Box::new(self.and()?));
        }
        self.depth -= 1;
        Ok(left)
    }

    fn and(&mut self) -> Result<Expr, Error> {
        let mut left = self.not()?;
        while self.take_word("AND") {
            left = Expr::And(Box::new(left), Box::new(self.not()?));
        }
        Ok(left)
    }

    fn not(&mut self) -> Result<Expr, Error> {
        if self.take_word("NOT") {
            self.enter()?;
            let inner = self.not()?;
            self.depth -= 1;
            return Ok(Expr::Not(Box::new(inner)));
        }
        self.comparison()
    }

    fn comparison(&mut self) -> Result<Expr, Error> {
        let left = self.sum()?;
        let compare = [
            ("=", Op::Eq),
            ("<>", Op::Ne),
            ("!=", Op::Ne),
            ("<=", Op::Le),
            (">=", Op::Ge),
            ("<", Op::Lt),
            (">", Op::Gt),
        ];
        for (symbol, op) in compare {
            if self.symbol(symbol) {
                return Ok(Expr::Binary(op, Box::new(left), Box::new(self.sum()?)));
            }
        }
        if self.take_word("IS") {
            let negated = self.take_word("NOT");
            if !self.take_word("NULL") {
                return Err(Error::new("only IS NULL and IS NOT NULL are supported"));
            }
            return Ok(Expr::IsNull(Box::new(left), negated));
        }
        let negated = self.word("NOT")
            && matches!(self.tokens.get(self.at + 1), Some(Token::Word(w))
                if w.eq_ignore_ascii_case("IN") || w.eq_ignore_ascii_case("BETWEEN"));
        if negated {
            self.at += 1;
        }
        if self.take_word("IN") {
            self.expect("(")?;
            let mut items = vec![self.or()?];
            while self.symbol(",") {
                items.push(self.or()?);
            }
            self.expect(")")?;
            return Ok(Expr::In(Box::new(left), items, negated));
        }
        if self.take_word("BETWEEN") {
            let low = self.sum()?;
            if !self.take_word("AND") {
                return Err(Error::new("BETWEEN needs AND"));
            }
            let high = self.sum()?;
            return Ok(Expr::Between(
                Box::new(left),
                Box::new(low),
                Box::new(high),
                negated,
            ));
        }
        Ok(left)
    }

    fn sum(&mut self) -> Result<Expr, Error> {
        let mut left = self.product()?;
        loop {
            let op = if self.symbol("+") {
                Op::Add
            } else if self.symbol("-") {
                Op::Sub
            } else {
                return Ok(left);
            };
            left = Expr::Binary(op, Box::new(left), Box::new(self.product()?));
        }
    }

    fn product(&mut self) -> Result<Expr, Error> {
        let mut left = self.unary()?;
        loop {
            let op = if self.symbol("*") {
                Op::Mul
            } else if self.symbol("/") {
                Op::Div
            } else if self.symbol("%") {
                Op::Rem
            } else {
                return Ok(left);
            };
            left = Expr::Binary(op, Box::new(left), Box::new(self.unary()?));
        }
    }

    fn unary(&mut self) -> Result<Expr, Error> {
        if self.symbol("-") {
            self.enter()?;
            let inner = self.unary()?;
            self.depth -= 1;
            return Ok(Expr::Neg(Box::new(inner)));
        }
        if self.symbol("+") {
            return self.unary();
        }
        self.primary()
    }

    fn primary(&mut self) -> Result<Expr, Error> {
        let token = self
            .tokens
            .get(self.at)
            .cloned()
            .ok_or_else(|| Error::new("the expression ends too soon"))?;
        self.at += 1;
        match token {
            Token::Number(text) => Ok(Expr::Lit(if text.contains(['e', 'E']) {
                Value::Float(
                    text.parse()
                        .map_err(|_| Error::new(format!("'{text}' is not a number")))?,
                )
            } else {
                Value::Num(Dec::parse(&text)?)
            })),
            Token::Text(text) => Ok(Expr::Lit(Value::Text(text))),
            Token::Aggregate(n) => Ok(Expr::Aggregate(n)),
            Token::Symbol("(") => {
                self.enter()?;
                let inner = self.or()?;
                self.depth -= 1;
                self.expect(")")?;
                Ok(inner)
            }
            Token::Quoted(name) => self.column(name),
            Token::Word(word) => {
                let upper = word.to_ascii_uppercase();
                match upper.as_str() {
                    "NULL" => Ok(Expr::Lit(Value::Null)),
                    "TRUE" => Ok(Expr::Lit(Value::Bool(true))),
                    "FALSE" => Ok(Expr::Lit(Value::Bool(false))),
                    "CASE" => self.case(),
                    "CAST" if matches!(self.peek(), Some(Token::Symbol("("))) => {
                        self.at += 1;
                        let inner = self.or()?;
                        if !self.take_word("AS") {
                            return Err(Error::new("CAST needs AS"));
                        }
                        let cast = self.cast_type()?;
                        self.expect(")")?;
                        Ok(Expr::Cast(Box::new(inner), cast))
                    }
                    "COALESCE" | "NULLIF" | "ABS"
                        if matches!(self.peek(), Some(Token::Symbol("("))) =>
                    {
                        self.at += 1;
                        let mut args = vec![self.or()?];
                        while self.symbol(",") {
                            args.push(self.or()?);
                        }
                        self.expect(")")?;
                        let name = match upper.as_str() {
                            "COALESCE" => "COALESCE",
                            "NULLIF" => "NULLIF",
                            _ => "ABS",
                        };
                        let arity_ok = match name {
                            "NULLIF" => args.len() == 2,
                            "ABS" => args.len() == 1,
                            _ => true,
                        };
                        if !arity_ok {
                            return Err(Error::new(format!(
                                "{name} has the wrong number of arguments"
                            )));
                        }
                        Ok(Expr::Function(name, args))
                    }
                    _ if matches!(self.peek(), Some(Token::Symbol("("))) => Err(Error::new(
                        format!("the function {upper} is not supported in a proof's formula"),
                    )),
                    _ => self.column(word),
                }
            }
            other => Err(Error::new(format!(
                "unexpected {other:?} in the expression"
            ))),
        }
    }

    fn column(&mut self, first: String) -> Result<Expr, Error> {
        let mut parts = vec![first];
        while self.symbol(".") {
            match self.tokens.get(self.at).cloned() {
                Some(Token::Word(w) | Token::Quoted(w)) => {
                    parts.push(w);
                    self.at += 1;
                }
                _ => return Err(Error::new("a column name follows a '.'")),
            }
        }
        Ok(Expr::Column(parts))
    }

    fn cast_type(&mut self) -> Result<Cast, Error> {
        let mut words = Vec::new();
        while let Some(Token::Word(word)) = self.peek() {
            words.push(word.to_ascii_uppercase());
            self.at += 1;
        }
        let mut arguments = Vec::new();
        if self.symbol("(") {
            loop {
                match self.tokens.get(self.at).cloned() {
                    Some(Token::Number(n)) => {
                        arguments.push(
                            n.parse::<u32>()
                                .map_err(|_| Error::new("a type's size is a whole number"))?,
                        );
                        self.at += 1;
                    }
                    _ => return Err(Error::new("a type's size is a number")),
                }
                if !self.symbol(",") {
                    break;
                }
            }
            self.expect(")")?;
        }
        Ok(match words.join(" ").as_str() {
            "DECIMAL" | "NUMERIC" | "DEC" => {
                Cast::Decimal(arguments.get(1).copied().or(if arguments.len() == 1 {
                    Some(0)
                } else {
                    None
                }))
            }
            "INT" | "INTEGER" | "BIGINT" | "SMALLINT" | "TINYINT" | "HUGEINT" | "INT4" | "INT8" => {
                Cast::Integer
            }
            "DOUBLE" | "DOUBLE PRECISION" | "FLOAT" | "REAL" | "FLOAT8" | "FLOAT4" => Cast::Double,
            "VARCHAR" | "TEXT" | "STRING" | "CHAR" | "CHARACTER VARYING" => Cast::Text,
            other => {
                return Err(Error::new(format!(
                    "CAST to {other} is not supported in a proof's formula"
                )));
            }
        })
    }

    fn case(&mut self) -> Result<Expr, Error> {
        if !self.word("WHEN") {
            return Err(Error::new("only CASE WHEN is supported"));
        }
        let mut ifs = Vec::new();
        while self.take_word("WHEN") {
            let condition = self.or()?;
            if !self.take_word("THEN") {
                return Err(Error::new("CASE WHEN needs THEN"));
            }
            ifs.push((condition, self.or()?));
        }
        let default = if self.take_word("ELSE") {
            Some(Box::new(self.or()?))
        } else {
            None
        };
        if !self.take_word("END") {
            return Err(Error::new("CASE needs END"));
        }
        Ok(Expr::Case(ifs, default))
    }
}

/// Reads an expression.
pub fn parse(text: &str) -> Result<Expr, Error> {
    if text.len() > MAX_TEXT {
        return Err(Error::new("the expression is too long"));
    }
    let tokens = tokenize(text)?;
    if tokens.len() > MAX_TOKENS {
        return Err(Error::new("the expression is too long"));
    }
    let mut parser = Parser {
        tokens,
        at: 0,
        depth: 0,
    };
    let expr = parser.or()?;
    if parser.at != parser.tokens.len() {
        return Err(Error::new(format!(
            "unexpected {:?} after the expression",
            parser.tokens[parser.at]
        )));
    }
    Ok(expr)
}

/// What an expression is evaluated over: one leaf's source rows, and the aggregates' results.
pub struct Context<'a> {
    pub rows: &'a [SourceRow],
    pub aggregates: &'a [Value],
}

/// The dotted name `parts` (all but its last part) names this relation: the whole name, or its
/// last parts (`orders` for `main.orders`), in either direction.
fn names(relation: &str, qualifier: &[String]) -> bool {
    let wanted = qualifier.join(".").to_lowercase();
    let have = relation.to_lowercase();
    have == wanted || have.ends_with(&format!(".{wanted}")) || wanted.ends_with(&format!(".{have}"))
}

fn lookup(context: &Context<'_>, parts: &[String]) -> Result<Value, Error> {
    let (column, qualifier) = parts.split_last().expect("a name");
    let mut found = None;
    for row in context.rows {
        if !qualifier.is_empty() && !names(&row.relation, qualifier) {
            continue;
        }
        let mut cells = row
            .values
            .iter()
            .filter(|(name, _)| name.eq_ignore_ascii_case(column));
        let cell = cells.next().map(|(_, value)| value);
        if cells.next().is_some() {
            return Err(Error::new(format!(
                "{} names more than one column of {}, which differ only in case",
                parts.join("."),
                row.relation
            )));
        }
        if let Some(value) = cell {
            if found.is_some() {
                return Err(Error::new(format!(
                    "{} names more than one row",
                    parts.join(".")
                )));
            }
            found = Some(value.clone());
        }
    }
    found.ok_or_else(|| Error::new(format!("no row holds the column {}", parts.join("."))))
}

fn truth(value: &Value) -> Result<Option<bool>, Error> {
    match value {
        Value::Null => Ok(None),
        Value::Bool(b) => Ok(Some(*b)),
        other => Err(Error::new(format!("{} is not a condition", other.show()))),
    }
}

fn number(value: &Value) -> Result<Option<(Dec, bool)>, Error> {
    match value {
        Value::Null => Ok(None),
        other => other
            .number()
            .map(Some)
            .ok_or_else(|| Error::new(format!("{} is not a number", other.show()))),
    }
}

/// `a / b` to 24 decimals, with whether it is inexact.
fn divide(a: Dec, b: Dec) -> Result<(Dec, bool), Error> {
    if b.is_zero() {
        return Err(Error::new("division by zero"));
    }
    let lift = |m: i128, by: u32| (0..by).try_fold(m, |m, _| m.checked_mul(10));
    let overflow = || Error::new("a quotient is too large for 128 bits");
    let mut numerator = lift(a.mantissa, b.scale).ok_or_else(overflow)?;
    let denominator = lift(b.mantissa, a.scale).ok_or_else(overflow)?;
    let mut scale = 0;
    while scale < 24 && numerator % denominator != 0 {
        match numerator.checked_mul(10) {
            Some(next) => numerator = next,
            None => break,
        }
        scale += 1;
    }
    let exact = numerator % denominator == 0;
    Ok((Dec::normalised(numerator / denominator, scale), !exact))
}

fn arithmetic(op: Op, a: Value, b: Value) -> Result<Value, Error> {
    let (Some((x, xi)), Some((y, yi))) = (number(&a)?, number(&b)?) else {
        return Ok(Value::Null);
    };
    let overflow = || Error::new("a product is too large for 128 bits");
    let (result, inexact) = match op {
        Op::Add => (x.plus(y)?, false),
        Op::Sub => (x.plus(y.negated())?, false),
        Op::Mul => {
            let mantissa = x.mantissa.checked_mul(y.mantissa).ok_or_else(overflow)?;
            let scale = x.scale + y.scale;
            if scale > super::value::MAX_SCALE {
                return Err(overflow());
            }
            (Dec::normalised(mantissa, scale), false)
        }
        Op::Div => divide(x, y)?,
        Op::Rem => {
            let (quotient, _) = divide(x, y)?;
            let whole = Dec::int(quotient.mantissa / 10i128.pow(quotient.scale));
            let product = arithmetic(Op::Mul, Value::Num(whole), Value::Num(y))?;
            let (product, _) = number(&product)?.expect("a number");
            (x.plus(product.negated())?, false)
        }
        _ => unreachable!("arithmetic"),
    };
    Ok(if inexact || xi || yi {
        Value::Float(result.to_f64())
    } else {
        Value::Num(result)
    })
}

/// `dec` rounded to `places` decimals, halves away from zero, as the warehouses cast.
fn round_to(dec: Dec, places: u32) -> Dec {
    if dec.scale <= places {
        return dec;
    }
    let divisor = 10i128.pow(dec.scale - places);
    let (quotient, remainder) = (dec.mantissa / divisor, dec.mantissa % divisor);
    let bump = if remainder.abs() * 2 >= divisor {
        dec.mantissa.signum()
    } else {
        0
    };
    Dec::normalised(quotient + bump, places)
}

fn cast(value: Value, kind: Cast) -> Result<Value, Error> {
    if matches!(value, Value::Null) {
        return Ok(Value::Null);
    }
    Ok(match kind {
        Cast::Text => Value::Text(value.show()),
        Cast::Double => match number(&value)? {
            Some((dec, _)) => Value::Float(dec.to_f64()),
            None => Value::Null,
        },
        Cast::Integer => match number(&value)? {
            Some((dec, inexact)) => {
                let whole = round_to(dec, 0);
                if inexact {
                    Value::Float(whole.to_f64())
                } else {
                    Value::Num(whole)
                }
            }
            None => Value::Null,
        },
        Cast::Decimal(places) => match number(&value)? {
            Some((dec, inexact)) => {
                let dec = places.map_or(dec, |p| round_to(dec, p));
                if inexact {
                    Value::Float(dec.to_f64())
                } else {
                    Value::Num(dec)
                }
            }
            None => Value::Null,
        },
    })
}

fn compare(a: &Value, b: &Value) -> Result<Option<Ordering>, Error> {
    if matches!(a, Value::Null) || matches!(b, Value::Null) {
        return Ok(None);
    }
    let text = |v: &Value| match v {
        Value::Text(t) | Value::Typed(_, t) => Some(t.clone()),
        _ => None,
    };
    let order = match (text(a), text(b)) {
        (Some(x), Some(y)) if !matches!((a, b), (Value::Typed(k, _), Value::Typed(l, _)) if k != l) => {
            Some(x.as_bytes().cmp(y.as_bytes()))
        }
        _ => a.order(b),
    };
    order
        .map(Some)
        .ok_or_else(|| Error::new(format!("cannot compare {} with {}", a.show(), b.show())))
}

fn bool_value(value: Option<bool>) -> Value {
    value.map_or(Value::Null, Value::Bool)
}

impl Expr {
    pub fn eval(&self, context: &Context<'_>) -> Result<Value, Error> {
        crate::stack::deeper(|| self.evaluate(context))
    }

    fn evaluate(&self, context: &Context<'_>) -> Result<Value, Error> {
        match self {
            Expr::Lit(value) => Ok(value.clone()),
            Expr::Column(parts) => lookup(context, parts),
            Expr::Aggregate(n) => context
                .aggregates
                .get(*n)
                .cloned()
                .ok_or_else(|| Error::new(format!("the formula has no aggregate ${n}"))),
            Expr::Neg(inner) => match number(&inner.eval(context)?)? {
                None => Ok(Value::Null),
                Some((dec, inexact)) => Ok(if inexact {
                    Value::Float(dec.negated().to_f64())
                } else {
                    Value::Num(dec.negated())
                }),
            },
            Expr::Binary(op, left, right) => {
                let (a, b) = (left.eval(context)?, right.eval(context)?);
                match op {
                    Op::Add | Op::Sub | Op::Mul | Op::Div | Op::Rem => arithmetic(*op, a, b),
                    _ => Ok(bool_value(compare(&a, &b)?.map(|order| match op {
                        Op::Eq => order.is_eq(),
                        Op::Ne => order.is_ne(),
                        Op::Lt => order.is_lt(),
                        Op::Le => order.is_le(),
                        Op::Gt => order.is_gt(),
                        _ => order.is_ge(),
                    }))),
                }
            }
            Expr::Not(inner) => Ok(bool_value(truth(&inner.eval(context)?)?.map(|b| !b))),
            Expr::And(left, right) => {
                let a = truth(&left.eval(context)?)?;
                if a == Some(false) {
                    return Ok(Value::Bool(false));
                }
                let b = truth(&right.eval(context)?)?;
                Ok(bool_value(match (a, b) {
                    (_, Some(false)) => Some(false),
                    (Some(true), Some(true)) => Some(true),
                    _ => None,
                }))
            }
            Expr::Or(left, right) => {
                let a = truth(&left.eval(context)?)?;
                if a == Some(true) {
                    return Ok(Value::Bool(true));
                }
                let b = truth(&right.eval(context)?)?;
                Ok(bool_value(match (a, b) {
                    (_, Some(true)) => Some(true),
                    (Some(false), Some(false)) => Some(false),
                    _ => None,
                }))
            }
            Expr::IsNull(inner, negated) => {
                let null = matches!(inner.eval(context)?, Value::Null);
                Ok(Value::Bool(null != *negated))
            }
            Expr::In(inner, items, negated) => {
                let needle = inner.eval(context)?;
                let mut unknown = matches!(needle, Value::Null);
                let mut found = false;
                for item in items {
                    match compare(&needle, &item.eval(context)?)? {
                        Some(order) if order.is_eq() => found = true,
                        Some(_) => {}
                        None => unknown = true,
                    }
                }
                Ok(if found {
                    Value::Bool(!negated)
                } else if unknown {
                    Value::Null
                } else {
                    Value::Bool(*negated)
                })
            }
            Expr::Between(inner, low, high, negated) => {
                let value = inner.eval(context)?;
                let above = compare(&value, &low.eval(context)?)?.map(Ordering::is_ge);
                let below = compare(&value, &high.eval(context)?)?.map(Ordering::is_le);
                let inside = match (above, below) {
                    (Some(false), _) | (_, Some(false)) => Some(false),
                    (Some(true), Some(true)) => Some(true),
                    _ => None,
                };
                Ok(bool_value(inside.map(|b| b != *negated)))
            }
            Expr::Case(ifs, default) => {
                for (condition, result) in ifs {
                    if truth(&condition.eval(context)?)? == Some(true) {
                        return result.eval(context);
                    }
                }
                default
                    .as_ref()
                    .map_or(Ok(Value::Null), |expr| expr.eval(context))
            }
            Expr::Cast(inner, kind) => cast(inner.eval(context)?, *kind),
            Expr::Function(name, args) => match *name {
                "COALESCE" => {
                    for arg in args {
                        let value = arg.eval(context)?;
                        if !matches!(value, Value::Null) {
                            return Ok(value);
                        }
                    }
                    Ok(Value::Null)
                }
                "NULLIF" => {
                    let (a, b) = (args[0].eval(context)?, args[1].eval(context)?);
                    Ok(if compare(&a, &b)?.is_some_and(Ordering::is_eq) {
                        Value::Null
                    } else {
                        a
                    })
                }
                _ => match number(&args[0].eval(context)?)? {
                    None => Ok(Value::Null),
                    Some((dec, inexact)) => {
                        let dec = if dec.mantissa < 0 { dec.negated() } else { dec };
                        Ok(if inexact {
                            Value::Float(dec.to_f64())
                        } else {
                            Value::Num(dec)
                        })
                    }
                },
            },
        }
    }

    /// The indices of the aggregates the expression reads.
    pub fn aggregates(&self, out: &mut Vec<usize>) {
        match self {
            Expr::Aggregate(n) => out.push(*n),
            Expr::Neg(a) | Expr::Not(a) | Expr::IsNull(a, _) => a.aggregates(out),
            Expr::Binary(_, a, b) | Expr::And(a, b) | Expr::Or(a, b) => {
                a.aggregates(out);
                b.aggregates(out);
            }
            Expr::In(a, items, _) => {
                a.aggregates(out);
                items.iter().for_each(|i| i.aggregates(out));
            }
            Expr::Between(a, b, c, _) => {
                a.aggregates(out);
                b.aggregates(out);
                c.aggregates(out);
            }
            Expr::Case(ifs, default) => {
                for (c, r) in ifs {
                    c.aggregates(out);
                    r.aggregates(out);
                }
                if let Some(d) = default {
                    d.aggregates(out);
                }
            }
            Expr::Function(_, args) => args.iter().for_each(|a| a.aggregates(out)),
            Expr::Cast(a, _) => a.aggregates(out),
            Expr::Lit(_) | Expr::Column(_) => {}
        }
    }

    /// Whether the expression reads a column of a source row.
    pub fn reads_columns(&self) -> bool {
        match self {
            Expr::Column(_) => true,
            Expr::Lit(_) | Expr::Aggregate(_) => false,
            Expr::Neg(a) | Expr::Not(a) | Expr::IsNull(a, _) => a.reads_columns(),
            Expr::Binary(_, a, b) | Expr::And(a, b) | Expr::Or(a, b) => {
                a.reads_columns() || b.reads_columns()
            }
            Expr::In(a, items, _) => a.reads_columns() || items.iter().any(Expr::reads_columns),
            Expr::Between(a, b, c, _) => {
                a.reads_columns() || b.reads_columns() || c.reads_columns()
            }
            Expr::Case(ifs, d) => {
                ifs.iter()
                    .any(|(c, r)| c.reads_columns() || r.reads_columns())
                    || d.as_ref().is_some_and(|d| d.reads_columns())
            }
            Expr::Function(_, args) => args.iter().any(Expr::reads_columns),
            Expr::Cast(a, _) => a.reads_columns(),
        }
    }
}

/// Whether a value computed from the rows is the value a proof states. Numbers are the same when
/// they are equal, or, where `loose`, within the rounding of floating point: the warehouse's
/// DOUBLE sums and divisions are not exact decimals. Whether to be loose is a matter of how the
/// value was computed, which the caller knows, never of how the stated value is written.
pub fn agree(computed: &Value, stated: &Value, loose: bool) -> bool {
    if computed == stated {
        return true;
    }
    if !loose {
        return false;
    }
    match (computed, stated) {
        (Value::Float(_) | Value::Num(_), Value::Float(_) | Value::Num(_)) => {
            let (x, y) = (
                computed.number().map(|(d, _)| d.to_f64()),
                stated.number().map(|(d, _)| d.to_f64()),
            );
            match (x, y) {
                (Some(x), Some(y)) => (x - y).abs() <= 1e-9 * x.abs().max(y.abs()).max(1.0),
                _ => false,
            }
        }
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;

    fn row(relation: &str, cells: &[(&str, Value)]) -> SourceRow {
        SourceRow {
            relation: relation.into(),
            values: cells
                .iter()
                .map(|(n, v)| ((*n).to_string(), v.clone()))
                .collect::<BTreeMap<_, _>>(),
        }
    }

    fn eval(text: &str, rows: &[SourceRow]) -> Value {
        parse(text)
            .unwrap()
            .eval(&Context {
                rows,
                aggregates: &[Value::int(10), Value::int(4)],
            })
            .unwrap()
    }

    #[test]
    fn arithmetic_is_exact_and_division_marks_inexact() {
        let rows = [row("main.pay", &[("amount", Value::int(4900))])];
        assert_eq!(
            eval("pay.amount / 100", &rows),
            Value::Num(Dec::parse("49").unwrap())
        );
        assert_eq!(
            eval("main.pay.amount * 0.1 + 0.2", &rows),
            Value::Num(Dec::parse("490.2").unwrap())
        );
        assert!(matches!(eval("1 / 3", &rows), Value::Float(_)));
        assert_eq!(eval("7 % 4", &rows), Value::int(3));
        assert_eq!(eval("-pay.amount + 1", &rows), Value::int(-4899));
        assert_eq!(
            eval("$0 / $1", &rows),
            Value::Num(Dec::parse("2.5").unwrap())
        );
    }

    #[test]
    fn conditions_use_three_valued_logic() {
        let rows = [row(
            "orders",
            &[
                ("status", Value::Text("done".into())),
                ("note", Value::Null),
                ("n", Value::int(5)),
            ],
        )];
        assert_eq!(
            eval("orders.status NOT IN ('returned', 'void')", &rows),
            Value::Bool(true)
        );
        assert_eq!(eval("orders.note = 'x'", &rows), Value::Null);
        assert_eq!(
            eval("orders.note IS NULL AND orders.n BETWEEN 1 AND 5", &rows),
            Value::Bool(true)
        );
        assert_eq!(eval("orders.note = 'x' OR TRUE", &rows), Value::Bool(true));
        assert_eq!(eval("NOT (orders.n > 3)", &rows), Value::Bool(false));
        assert_eq!(eval("orders.n NOT IN (1, NULL)", &rows), Value::Null);
        assert_eq!(
            eval(
                "CASE WHEN orders.n > 9 THEN 1 WHEN orders.n > 3 THEN 2 ELSE 3 END",
                &rows
            ),
            Value::int(2)
        );
        assert_eq!(
            eval("COALESCE(orders.note, 'none')", &rows),
            Value::Text("none".into())
        );
        assert_eq!(eval("NULLIF(orders.n, 5)", &rows), Value::Null);
        assert_eq!(eval("ABS(-3)", &rows), Value::int(3));
    }

    #[test]
    fn casts_round_as_a_warehouse_does() {
        let rows = [row(
            "t",
            &[
                ("c", Value::int(4999)),
                ("d", Value::Num(Dec::parse("2.5").unwrap())),
            ],
        )];
        assert_eq!(
            eval("CAST(t.c AS DECIMAL(14, 2)) / 100", &rows),
            Value::Num(Dec::parse("49.99").unwrap())
        );
        assert_eq!(eval("CAST(t.d AS INTEGER)", &rows), Value::int(3));
        assert_eq!(eval("CAST(-t.d AS BIGINT)", &rows), Value::int(-3));
        assert_eq!(eval("CAST(t.d AS DECIMAL(10, 0))", &rows), Value::int(3));
        assert_eq!(
            eval("CAST(1.005 AS DECIMAL(10, 2))", &rows),
            Value::Num(Dec::parse("1.01").unwrap())
        );
        assert_eq!(
            eval("CAST(t.c AS VARCHAR)", &rows),
            Value::Text("4999".into())
        );
        assert!(matches!(
            eval("CAST(t.c AS DOUBLE)", &rows),
            Value::Float(_)
        ));
        assert_eq!(eval("CAST(NULL AS INT)", &rows), Value::Null);
    }

    #[test]
    fn dates_compare_with_text() {
        let rows = [row(
            "o",
            &[("d", Value::Typed("date".into(), "2024-03-01".into()))],
        )];
        assert_eq!(eval("o.d >= '2024-01-01'", &rows), Value::Bool(true));
        assert_eq!(eval("o.d < '2024-01-01'", &rows), Value::Bool(false));
    }

    #[test]
    fn what_is_not_supported_does_not_parse() {
        for text in [
            "lower(a.b)",
            "a.b ||",
            "a.b LIKE 'x'",
            "CAST(a.b AS JSON)",
            "a.b +",
            "(1",
            "1 2",
        ] {
            assert!(parse(text).is_err(), "{text}");
        }
    }

    #[test]
    fn a_missing_or_ambiguous_column_is_an_error() {
        let rows = [
            row("a", &[("x", Value::int(1))]),
            row("b", &[("x", Value::int(2))]),
        ];
        let context = Context {
            rows: &rows,
            aggregates: &[],
        };
        assert!(parse("c.x").unwrap().eval(&context).is_err());
        assert!(parse("x").unwrap().eval(&context).is_err());
        assert_eq!(parse("b.x").unwrap().eval(&context).unwrap(), Value::int(2));
    }

    #[test]
    fn floats_agree_within_rounding_and_decimals_do_not() {
        assert!(agree(
            &Value::Float(0.30000000000000004),
            &Value::Num(Dec::parse("0.3").unwrap()),
            true
        ));
        assert!(!agree(
            &Value::Num(Dec::parse("0.3").unwrap()),
            &Value::Num(Dec::parse("0.30001").unwrap()),
            false
        ));
        assert!(!agree(&Value::Float(1.0), &Value::Float(1.01), true));
    }

    #[test]
    fn deep_nesting_is_refused() {
        let text = format!("{}1{}", "(".repeat(200), ")".repeat(200));
        assert!(parse(&text).is_err());
    }
}

//! The expression language of Mapping Data Flows, translated to SQL.
//!
//! `iif(qty > 0, price * qty, 0)` is `CASE WHEN qty > 0 THEN price * qty ELSE 0 END`, with each
//! column read replaced by the formula of the column it is in the stream before, so a formula
//! always stands over the columns the data came from. Functions SQL has under another name are
//! renamed; the others are kept as calls of that name, which the formula identity test treats as
//! unknown functions of their arguments.

use super::script::{bare_name, unquote};
use crate::plan::val::Val;

/// How deep an expression may nest before it is refused, so a hostile one cannot exhaust the stack.
const MAX_DEPTH: usize = 64;

#[derive(Debug, Clone, PartialEq)]
pub enum Ast {
    Number(String),
    Text(String),
    Column {
        stream: Option<String>,
        name: String,
    },
    Parameter(String),
    /// `$$` or `$name` of a pattern rule.
    Pattern,
    Call(String, Vec<Ast>),
    Binary(&'static str, Box<Ast>, Box<Ast>),
    Not(Box<Ast>),
    Negate(Box<Ast>),
    Path(Box<Ast>, String),
    Index(Box<Ast>, Box<Ast>),
}

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Number(String),
    Text(String),
    /// A double-quoted string with `{expression}` parts in it.
    Interpolated(String),
    Name {
        stream: Option<String>,
        name: String,
    },
    Dollar(String),
    Op(&'static str),
}

const OPERATORS: [&str; 22] = [
    "->", "<=>", "||", "&&", "==", "!=", "<=", ">=", "<", ">", "+", "-", "*", "/", "%", "!", "(",
    ")", ",", ".", "[", "]",
];

fn lex(text: &str) -> Result<Vec<Tok>, String> {
    let chars: Vec<char> = text.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    let word = |chars: &[char], mut i: usize| -> (String, usize) {
        let start = i;
        while i < chars.len() && (chars[i].is_alphanumeric() || chars[i] == '_') {
            i += 1;
        }
        (chars[start..i].iter().collect(), i)
    };
    let braced = |chars: &[char], i: usize| -> Option<(String, usize)> {
        let end = chars[i..].iter().position(|&c| c == '}')? + i;
        Some((chars[i + 1..end].iter().collect(), end + 1))
    };
    while i < chars.len() {
        let c = chars[i];
        if c.is_whitespace() {
            i += 1;
        } else if c == '\'' || c == '"' {
            let mut raw = String::new();
            raw.push(c);
            i += 1;
            loop {
                match chars.get(i) {
                    None => return Err("an unclosed string".to_string()),
                    Some('\\') => {
                        raw.push('\\');
                        if let Some(&n) = chars.get(i + 1) {
                            raw.push(n);
                        }
                        i += 2;
                    }
                    Some(&q) if q == c => {
                        raw.push(q);
                        i += 1;
                        break;
                    }
                    Some(&other) => {
                        raw.push(other);
                        i += 1;
                    }
                }
            }
            let text = unquote(&raw).unwrap_or_default();
            out.push(if c == '"' && text.contains('{') && text.contains('}') {
                Tok::Interpolated(text)
            } else {
                Tok::Text(text)
            });
        } else if c.is_ascii_digit()
            || (c == '.' && chars.get(i + 1).is_some_and(char::is_ascii_digit))
        {
            let start = i;
            while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
                i += 1;
            }
            let number: String = chars[start..i].iter().collect();
            // A suffix such as L, D or f marks the type; it is not part of the number.
            if i < chars.len() && matches!(chars[i], 'L' | 'l' | 'D' | 'd' | 'F' | 'f') {
                i += 1;
            }
            out.push(Tok::Number(number));
        } else if c == '$' {
            let mut j = i + 1;
            while j < chars.len()
                && (chars[j].is_alphanumeric() || chars[j] == '_' || chars[j] == '$')
            {
                j += 1;
            }
            out.push(Tok::Dollar(chars[i + 1..j].iter().collect()));
            i = j;
        } else if c == '#' {
            return Err("a `#` variable is evaluated at run time".to_string());
        } else if c == '{' || c.is_alphabetic() || c == '_' {
            let (name, next) = if c == '{' {
                braced(&chars, i).ok_or("an unclosed {name}")?
            } else {
                word(&chars, i)
            };
            i = next;
            let mut stream = None;
            let mut name = name;
            if chars.get(i) == Some(&'@') {
                i += 1;
                let (column, next) = if chars.get(i) == Some(&'{') {
                    braced(&chars, i).ok_or("an unclosed {name}")?
                } else {
                    word(&chars, i)
                };
                stream = Some(name);
                name = column;
                i = next;
            }
            out.push(Tok::Name { stream, name });
        } else {
            let rest: String = chars[i..].iter().take(3).collect();
            match OPERATORS.iter().find(|op| rest.starts_with(**op)) {
                Some(op) => {
                    out.push(Tok::Op(op));
                    i += op.chars().count();
                }
                None => return Err(format!("`{c}` is not read")),
            }
        }
    }
    Ok(out)
}

struct Parser {
    tokens: Vec<Tok>,
    at: usize,
}

pub fn parse(text: &str) -> Result<Ast, String> {
    parse_at(text, 0)
}

fn parse_at(text: &str, depth: usize) -> Result<Ast, String> {
    if depth > MAX_DEPTH {
        return Err("it nests too deep".to_string());
    }
    let tokens = lex(text)?;
    if tokens.is_empty() {
        return Err("it is empty".to_string());
    }
    let mut parser = Parser { tokens, at: 0 };
    let ast = parser.binary(0, depth)?;
    if parser.at != parser.tokens.len() {
        return Err("it is not read to its end".to_string());
    }
    Ok(ast)
}

fn precedence(op: &str) -> Option<(usize, &'static str)> {
    Some(match op {
        "||" => (1, "OR"),
        "&&" => (2, "AND"),
        "==" => (3, "="),
        "!=" => (3, "<>"),
        "<=>" => (3, "IS NOT DISTINCT FROM"),
        "<" => (4, "<"),
        ">" => (4, ">"),
        "<=" => (4, "<="),
        ">=" => (4, ">="),
        "+" => (5, "+"),
        "-" => (5, "-"),
        "*" => (6, "*"),
        "/" => (6, "/"),
        "%" => (6, "%"),
        _ => return None,
    })
}

impl Parser {
    fn peek(&self) -> Option<&Tok> {
        self.tokens.get(self.at)
    }

    fn op(&self, op: &str) -> bool {
        matches!(self.peek(), Some(Tok::Op(o)) if *o == op)
    }

    fn binary(&mut self, min: usize, depth: usize) -> Result<Ast, String> {
        if depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        let mut left = self.unary(depth)?;
        while let Some(Tok::Op(op)) = self.peek().cloned() {
            let Some((level, sql)) = precedence(op) else {
                break;
            };
            if level < min {
                break;
            }
            self.at += 1;
            let right = self.binary(level + 1, depth + 1)?;
            left = Ast::Binary(sql, Box::new(left), Box::new(right));
        }
        Ok(left)
    }

    fn unary(&mut self, depth: usize) -> Result<Ast, String> {
        if depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        if self.op("!") {
            self.at += 1;
            return Ok(Ast::Not(Box::new(self.unary(depth + 1)?)));
        }
        if self.op("-") {
            self.at += 1;
            return Ok(Ast::Negate(Box::new(self.unary(depth + 1)?)));
        }
        self.postfix(depth)
    }

    fn postfix(&mut self, depth: usize) -> Result<Ast, String> {
        let mut value = self.primary(depth)?;
        loop {
            if self.op(".") {
                self.at += 1;
                let Some(Tok::Name { stream: None, name }) = self.peek().cloned() else {
                    return Err("a name is missing after a dot".to_string());
                };
                self.at += 1;
                value = Ast::Path(Box::new(value), name);
            } else if self.op("[") {
                self.at += 1;
                let index = self.binary(0, depth + 1)?;
                if !self.op("]") {
                    return Err("an unclosed index".to_string());
                }
                self.at += 1;
                value = Ast::Index(Box::new(value), Box::new(index));
            } else {
                return Ok(value);
            }
        }
    }

    fn primary(&mut self, depth: usize) -> Result<Ast, String> {
        match self.peek().cloned() {
            Some(Tok::Number(n)) => {
                self.at += 1;
                Ok(Ast::Number(n))
            }
            Some(Tok::Text(t)) => {
                self.at += 1;
                Ok(Ast::Text(t))
            }
            Some(Tok::Interpolated(t)) => {
                self.at += 1;
                interpolation(&t, depth)
            }
            Some(Tok::Dollar(name)) => {
                self.at += 1;
                Ok(if name.is_empty() || name.starts_with('$') {
                    Ast::Pattern
                } else {
                    Ast::Parameter(name)
                })
            }
            Some(Tok::Name { stream, name }) => {
                self.at += 1;
                if stream.is_none() && self.op("(") {
                    self.at += 1;
                    let mut args = Vec::new();
                    if !self.op(")") {
                        loop {
                            args.push(self.binary(0, depth + 1)?);
                            if self.op("->") {
                                return Err("a lambda is evaluated at run time".to_string());
                            }
                            if self.op(",") {
                                self.at += 1;
                            } else {
                                break;
                            }
                        }
                    }
                    if !self.op(")") {
                        return Err("an unclosed bracket".to_string());
                    }
                    self.at += 1;
                    Ok(Ast::Call(name, args))
                } else {
                    Ok(Ast::Column { stream, name })
                }
            }
            Some(Tok::Op("(")) => {
                self.at += 1;
                let inner = self.binary(0, depth + 1)?;
                if !self.op(")") {
                    return Err("an unclosed bracket".to_string());
                }
                self.at += 1;
                Ok(inner)
            }
            _ => Err("it is not an expression".to_string()),
        }
    }
}

/// `"{name}-{region}"`: the text between braces is an expression, and the string is the concatenation
/// of its parts.
fn interpolation(text: &str, depth: usize) -> Result<Ast, String> {
    let mut parts: Vec<Ast> = Vec::new();
    let mut literal = String::new();
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if c != '{' {
            literal.push(c);
            continue;
        }
        let mut inner = String::new();
        let mut open = 1usize;
        for n in chars.by_ref() {
            match n {
                '{' => open += 1,
                '}' => open -= 1,
                _ => {}
            }
            if open == 0 {
                break;
            }
            inner.push(n);
        }
        if open != 0 {
            return Err("an unclosed brace in a string".to_string());
        }
        if !literal.is_empty() {
            parts.push(Ast::Text(std::mem::take(&mut literal)));
        }
        parts.push(parse_at(&inner, depth + 1)?);
    }
    if !literal.is_empty() {
        parts.push(Ast::Text(literal));
    }
    Ok(match parts.len() {
        1 => parts.remove(0),
        _ => Ast::Call("concat".to_string(), parts),
    })
}

/// What an expression reads its columns and parameters from.
pub trait Scope {
    /// The value of a column of the stream (`stream@name`, or `name`); a column the stream does
    /// not have is the scope's to report, and is a value of no formula that reads nothing.
    fn column(&mut self, stream: Option<&str>, name: &str) -> Val;
    /// The value of a data flow parameter.
    fn parameter(&mut self, name: &str) -> Val;
}

pub fn translate(ast: &Ast, scope: &mut dyn Scope) -> Val {
    match ast {
        Ast::Number(n) => Val::literal(n.clone(), false),
        Ast::Text(t) => Val::string(t),
        Ast::Column { stream, name } => scope.column(stream.as_deref(), &bare_name(name)),
        Ast::Parameter(name) => scope.parameter(name),
        Ast::Pattern => Val::unknown(Vec::new()),
        Ast::Not(a) => {
            let v = translate(a, scope);
            Val::combine(v.wrapped().map(|t| format!("NOT {t}")), &[v], false)
        }
        Ast::Negate(a) => {
            let v = translate(a, scope);
            Val::combine(v.wrapped().map(|t| format!("-{t}")), &[v], false)
        }
        Ast::Binary(op, l, r) => {
            let (left, right) = (translate(l, scope), translate(r, scope));
            if *op == "+" && (left.string || right.string) {
                // ADF's `+` on strings is NULL when either side is, as `||` is, and unlike
                // CONCAT; a side that is not known to be a string leaves the formula unsaid.
                return if left.string && right.string {
                    Val::binary(&left, "||", &right).with_string(true)
                } else {
                    Val::combine(None, &[left, right], false).with_string(true)
                };
            }
            let combined = Val::binary(&left, op, &right);
            combined.with_string(false)
        }
        Ast::Path(base, field) => {
            if let Ast::Column { stream, name } = base.as_ref() {
                let dotted = format!("{}.{field}", bare_name(name));
                return scope.column(stream.as_deref(), &dotted);
            }
            let v = translate(base, scope);
            Val::combine(None, &[v], true)
        }
        Ast::Index(base, index) => {
            let (v, i) = (translate(base, scope), translate(index, scope));
            Val::combine(None, &[v, i], true)
        }
        Ast::Call(name, args) => {
            let values: Vec<Val> = args.iter().map(|a| translate(a, scope)).collect();
            call(name, values)
        }
    }
}

fn texts(args: &[Val]) -> Option<Vec<String>> {
    args.iter().map(Val::wrapped).collect()
}

/// A function of ADF's, as SQL.
fn call(name: &str, args: Vec<Val>) -> Val {
    let lower = name.to_ascii_lowercase();
    let n = args.len();
    let literal = |v: &Val| v.text.as_deref().and_then(|t| t.parse::<u32>().ok());
    // A conversion with a format or a locale is not a CAST, which has neither.
    let cast = |sql: &str, args: &[Val]| -> Val {
        if args.len() != 1 {
            return Val::combine(None, args, true);
        }
        let text = args[0].wrapped().map(|t| format!("CAST({t} AS {sql})"));
        Val::combine(text, args, true)
    };
    match (lower.as_str(), n) {
        ("true", 0) => Val::literal("TRUE", false),
        ("false", 0) => Val::literal("FALSE", false),
        ("null", 0) => Val::literal("NULL", false),
        ("iif", 2 | 3) => {
            let text = texts(&args).map(|t| match t.as_slice() {
                [c, a] => format!("CASE WHEN {c} THEN {a} END"),
                [c, a, b] => format!("CASE WHEN {c} THEN {a} ELSE {b} END"),
                _ => unreachable!(),
            });
            let string = args[1].string;
            Val::combine(text, &args, true).with_string(string)
        }
        ("coalesce", 2..) | ("iifnull", 2) => {
            let string = args.iter().any(|a| a.string);
            Val::call("COALESCE", &args).with_string(string)
        }
        ("iifnull", _) => Val::combine(None, &args, true),
        ("case", 3..) => {
            let text = texts(&args).map(|t| {
                let mut out = String::from("CASE");
                let (pairs, rest) = t.as_chunks::<2>();
                for pair in pairs {
                    out.push_str(&format!(" WHEN {} THEN {}", pair[0], pair[1]));
                }
                if let [default] = rest {
                    out.push_str(&format!(" ELSE {default}"));
                }
                out.push_str(" END");
                out
            });
            Val::combine(text, &args, true)
        }
        ("isnull", 1) => {
            let text = args[0].wrapped().map(|t| format!("{t} IS NULL"));
            Val::combine(text, &args, false)
        }
        ("tostring", 1..) => cast("VARCHAR", &args).with_string(true),
        // Strings that mean true are more than a cast reads, and a day of the week is numbered
        // by the database; neither is said in SQL here.
        ("toboolean", _) | ("dayofweek", _) => Val::combine(None, &args, true),
        ("tointeger", 1..) => cast("INT", &args),
        ("tolong", 1..) => cast("BIGINT", &args),
        ("toshort", 1..) => cast("SMALLINT", &args),
        ("tobyte", 1..) => cast("TINYINT", &args),
        ("tofloat", 1..) => cast("FLOAT", &args),
        ("todouble", 1..) => cast("DOUBLE", &args),
        ("todate", 1..) => cast("DATE", &args),
        ("totimestamp", 1..) => cast("TIMESTAMP", &args),
        ("todecimal", 1..) => {
            let sql = match (args.get(1).and_then(literal), args.get(2).and_then(literal)) {
                (Some(p), Some(s)) if n == 3 => format!("DECIMAL({p}, {s})"),
                (Some(p), None) if n == 2 => format!("DECIMAL({p})"),
                _ => return Val::combine(None, &args, true),
            };
            cast(&sql, &args[..1]).with_reads_of(&args)
        }
        ("concat", _) => {
            let text = texts(&args).map(|t| t.join(" || "));
            Val::combine(text.filter(|_| n > 0), &args, n == 1 && args[0].atom).with_string(true)
        }
        ("concatws", _) => Val::combine(None, &args, true).with_string(true),
        // ADF's `log(x, base)` takes its base second, which SQL dialects do not agree on.
        ("log", 1) => Val::call("LN", &args),
        ("log", 2) => {
            let text = texts(&args).map(|t| format!("(LN({}) / LN({}))", t[0], t[1]));
            Val::combine(text, &args, true)
        }
        ("log10", 1) => Val::call("LOG10", &args),
        // Which row is first is not what ANY_VALUE says.
        ("first" | "last", _) => aggregated(Val::combine(None, &args, true)),
        ("trim" | "ltrim" | "rtrim", 2..) => Val::combine(None, &args, true).with_string(true),
        ("replace", 2) => {
            let text = texts(&args).map(|t| format!("REPLACE({}, {}, '')", t[0], t[1]));
            Val::combine(text, &args, true).with_string(true)
        }
        ("countdistinct", 2..) => aggregated(Val::combine(None, &args, true)),
        (
            "upper" | "lower" | "trim" | "ltrim" | "rtrim" | "replace" | "left" | "right" | "lpad"
            | "rpad" | "reverse" | "initcap" | "substring" | "regexreplace",
            _,
        ) => {
            let sql = match lower.as_str() {
                "regexreplace" => "REGEXP_REPLACE".to_string(),
                other => other.to_ascii_uppercase(),
            };
            Val::call(&sql, &args).with_string(true)
        }
        ("length", 1) => Val::call("LENGTH", &args),
        ("ceil", 1) => Val::call("CEIL", &args),
        ("pow" | "power", 2) => Val::call("POWER", &args),
        ("mod", 2) => Val::binary(&args[0], "%", &args[1]),
        ("add", 2) => Val::binary(&args[0], "+", &args[1]),
        ("minus", 2) => Val::binary(&args[0], "-", &args[1]),
        ("multiply", 2) => Val::binary(&args[0], "*", &args[1]),
        ("divide", 2) => Val::binary(&args[0], "/", &args[1]),
        ("currentdate", _) => Val::literal("CURRENT_DATE", false),
        ("currenttimestamp" | "currentutc", _) => Val::literal("CURRENT_TIMESTAMP", false),
        ("sum" | "avg" | "min" | "max", 1) => aggregate(&lower.to_ascii_uppercase(), &args),
        ("count", 0) => aggregated(Val::literal("COUNT(*)", false)),
        ("count", _) => aggregate("COUNT", &args),
        ("countdistinct", 1) => {
            let text = args[0].wrapped().map(|t| format!("COUNT(DISTINCT {t})"));
            aggregated(Val::combine(text, &args, true))
        }
        ("sumdistinct", 1) => {
            let text = args[0].wrapped().map(|t| format!("SUM(DISTINCT {t})"));
            aggregated(Val::combine(text, &args, true))
        }
        ("collect", 1) => aggregate("ARRAY_AGG", &args),
        ("sumif" | "avgif" | "minif" | "maxif", 2) => {
            let function = lower.trim_end_matches("if").to_ascii_uppercase();
            let text =
                texts(&args).map(|t| format!("{function}(CASE WHEN {} THEN {} END)", t[0], t[1]));
            aggregated(Val::combine(text, &args, true))
        }
        ("countif", 1) => {
            let text = args[0]
                .wrapped()
                .map(|t| format!("COUNT(CASE WHEN {t} THEN 1 END)"));
            aggregated(Val::combine(text, &args, true))
        }
        _ => {
            let sql = name.to_ascii_uppercase();
            Val::call(&sql, &args)
        }
    }
}

fn aggregate(function: &str, args: &[Val]) -> Val {
    aggregated(Val::call(function, args))
}

fn aggregated(mut v: Val) -> Val {
    v.aggregate = true;
    v
}

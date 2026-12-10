//! SSIS's expression language, translated to SQL as a derived column's formula.
//!
//! A package stores each expression with its columns as `#{lineage id}`, which names the column
//! exactly; the friendly form names them `[like this]`. Variables and parameters that hold a
//! literal are that literal, and the others are a call that names them.

use crate::plan::val::Val;

const MAX_DEPTH: usize = 64;

/// What an expression's names stand for.
pub trait Names {
    fn lineage(&mut self, id: &str) -> Val;
    fn column(&mut self, name: &str) -> Val;
    fn variable(&mut self, name: &str) -> Val;
}

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Number(String),
    Text(String),
    Lineage(String),
    Column(String),
    Variable(String),
    Word(String),
    Op(&'static str),
}

const OPERATORS: [&str; 24] = [
    "||", "&&", "==", "!=", "<=", ">=", "<<", ">>", "<", ">", "+", "-", "*", "/", "%", "!", "?",
    ":", "(", ")", ",", "|", "&", "^",
];

fn lex(text: &str) -> Result<Vec<Tok>, String> {
    let chars: Vec<char> = text.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if c.is_whitespace() {
            i += 1;
        } else if c == '#' && chars.get(i + 1) == Some(&'{') {
            let end = chars[i..]
                .iter()
                .position(|&x| x == '}')
                .ok_or("an unclosed #{")?
                + i;
            out.push(Tok::Lineage(chars[i + 2..end].iter().collect()));
            i = end + 1;
        } else if c == '[' {
            let end = chars[i..]
                .iter()
                .position(|&x| x == ']')
                .ok_or("an unclosed [")?
                + i;
            out.push(Tok::Column(chars[i + 1..end].iter().collect()));
            i = end + 1;
        } else if c == '@' && chars.get(i + 1) == Some(&'[') {
            let end = chars[i..]
                .iter()
                .position(|&x| x == ']')
                .ok_or("an unclosed @[")?
                + i;
            out.push(Tok::Variable(chars[i + 2..end].iter().collect()));
            i = end + 1;
        } else if c == '$' {
            let start = i;
            i += 1;
            while i < chars.len() && (chars[i].is_alphanumeric() || matches!(chars[i], ':' | '_')) {
                i += 1;
            }
            out.push(Tok::Variable(chars[start + 1..i].iter().collect()));
        } else if c == '"' {
            let mut text = String::new();
            i += 1;
            loop {
                match chars.get(i) {
                    None => return Err("an unclosed string".to_string()),
                    Some('\\') => {
                        let Some(&n) = chars.get(i + 1) else {
                            return Err("an unclosed string".to_string());
                        };
                        i += 2;
                        text.push(match n {
                            'a' => '\u{7}',
                            'b' => '\u{8}',
                            'f' => '\u{c}',
                            'n' => '\n',
                            'r' => '\r',
                            't' => '\t',
                            'v' => '\u{b}',
                            '"' => '"',
                            '\\' => '\\',
                            // `\xhhhh`: a character of four hexadecimal digits.
                            'x' => {
                                let hex: String = chars.iter().skip(i).take(4).collect();
                                let code = (hex.len() == 4)
                                    .then(|| u32::from_str_radix(&hex, 16).ok())
                                    .flatten()
                                    .and_then(char::from_u32)
                                    .ok_or("an escape of hexadecimal digits that is not one")?;
                                i += 4;
                                code
                            }
                            other => return Err(format!("the escape \\{other} is not read")),
                        });
                    }
                    Some('"') => {
                        i += 1;
                        break;
                    }
                    Some(&other) => {
                        text.push(other);
                        i += 1;
                    }
                }
            }
            out.push(Tok::Text(text));
        } else if c.is_ascii_digit() {
            let start = i;
            while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
                i += 1;
            }
            let number: String = chars[start..i].iter().collect();
            if i < chars.len() && matches!(chars[i], 'L' | 'l' | 'F' | 'f' | 'U' | 'u') {
                i += 1;
            }
            out.push(Tok::Number(number));
        } else if c.is_alphabetic() || c == '_' {
            let start = i;
            while i < chars.len() && (chars[i].is_alphanumeric() || chars[i] == '_') {
                i += 1;
            }
            out.push(Tok::Word(chars[start..i].iter().collect()));
        } else {
            let rest: String = chars[i..].iter().take(2).collect();
            match OPERATORS.iter().find(|op| rest.starts_with(**op)) {
                Some(op) => {
                    out.push(Tok::Op(op));
                    i += op.len();
                }
                None => return Err(format!("`{c}` is not read")),
            }
        }
    }
    Ok(out)
}

struct Reader<'a> {
    tokens: Vec<Tok>,
    at: usize,
    names: &'a mut dyn Names,
}

/// The value of an expression, or why it is not read.
pub fn translate(text: &str, names: &mut dyn Names) -> Result<Val, String> {
    let tokens = lex(text)?;
    if tokens.is_empty() {
        return Err("it is empty".to_string());
    }
    let mut reader = Reader {
        tokens,
        at: 0,
        names,
    };
    let value = reader.ternary(0)?;
    if reader.at != reader.tokens.len() {
        return Err("it is not read to its end".to_string());
    }
    Ok(value)
}

fn level(op: &str) -> Option<(usize, &'static str)> {
    Some(match op {
        "||" => (1, "OR"),
        "&&" => (2, "AND"),
        "|" => (3, "|"),
        "^" => (4, "^"),
        "&" => (5, "&"),
        "==" => (6, "="),
        "!=" => (6, "<>"),
        "<" => (7, "<"),
        ">" => (7, ">"),
        "<=" => (7, "<="),
        ">=" => (7, ">="),
        "<<" => (8, "<<"),
        ">>" => (8, ">>"),
        "+" => (9, "+"),
        "-" => (9, "-"),
        "*" => (10, "*"),
        "/" => (10, "/"),
        "%" => (10, "%"),
        _ => return None,
    })
}

impl Reader<'_> {
    fn op(&self, op: &str) -> bool {
        matches!(self.tokens.get(self.at), Some(Tok::Op(o)) if *o == op)
    }

    fn ternary(&mut self, depth: usize) -> Result<Val, String> {
        if depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        let condition = self.binary(1, depth + 1)?;
        if !self.op("?") {
            return Ok(condition);
        }
        self.at += 1;
        let yes = self.ternary(depth + 1)?;
        if !self.op(":") {
            return Err("a `:` is missing".to_string());
        }
        self.at += 1;
        let no = self.ternary(depth + 1)?;
        let text = match (condition.wrapped(), yes.wrapped(), no.wrapped()) {
            // A condition that is NULL gives NULL in SSIS, where `ELSE` would take the other value.
            (Some(c), Some(y), Some(n)) => {
                Some(format!("CASE WHEN {c} THEN {y} WHEN NOT {c} THEN {n} END"))
            }
            _ => None,
        };
        let string = yes.string;
        Ok(Val::combine(text, &[condition, yes, no], true).with_string(string))
    }

    fn binary(&mut self, min: usize, depth: usize) -> Result<Val, String> {
        if depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        let mut left = self.unary(depth + 1)?;
        while let Some(Tok::Op(op)) = self.tokens.get(self.at).cloned() {
            let Some((at, sql)) = level(op) else { break };
            if at < min {
                break;
            }
            self.at += 1;
            let right = self.binary(at + 1, depth + 1)?;
            // A string plus a string is `||`, which is NULL when either side is, as SSIS's `+`
            // is; a string plus anything else is not an expression SSIS accepts.
            left = if sql == "+" && (left.string || right.string) {
                if left.string && right.string {
                    Val::binary(&left, "||", &right).with_string(true)
                } else {
                    Val::combine(None, &[left, right], false).with_string(true)
                }
            } else {
                Val::binary(&left, sql, &right)
            };
        }
        Ok(left)
    }

    fn unary(&mut self, depth: usize) -> Result<Val, String> {
        if depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        if self.op("!") || self.op("-") {
            let minus = self.op("-");
            self.at += 1;
            let v = self.unary(depth + 1)?;
            let text = v.wrapped().map(|t| {
                if minus {
                    format!("-{t}")
                } else {
                    format!("NOT {t}")
                }
            });
            return Ok(Val::combine(text, &[v], false));
        }
        // A cast: `(DT_WSTR, 50) expression`.
        if self.op("(")
            && let Some(Tok::Word(w)) = self.tokens.get(self.at + 1)
            && w.starts_with("DT_")
        {
            let ty = w.clone();
            self.at += 2;
            let mut args: Vec<String> = Vec::new();
            while self.op(",") {
                self.at += 1;
                if let Some(Tok::Number(n)) = self.tokens.get(self.at) {
                    args.push(n.clone());
                    self.at += 1;
                }
            }
            if !self.op(")") {
                return Err("an unclosed cast".to_string());
            }
            self.at += 1;
            let v = self.unary(depth + 1)?;
            let sql = cast_type(&ty, &args);
            let text = match (&sql, v.wrapped()) {
                (Some(sql), Some(t)) => Some(format!("CAST({t} AS {sql})")),
                _ => None,
            };
            let string = matches!(ty.as_str(), "DT_WSTR" | "DT_STR");
            return Ok(Val::combine(text, &[v], true).with_string(string));
        }
        self.primary(depth + 1)
    }

    /// The call of function `name`, with the opening bracket next.
    fn call_of(&mut self, name: String, depth: usize) -> Result<Val, String> {
        self.at += 1;
        let mut args = Vec::new();
        if !self.op(")") {
            loop {
                args.push(self.ternary(depth + 1)?);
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
        Ok(call(&name, args))
    }

    fn primary(&mut self, depth: usize) -> Result<Val, String> {
        let token = self.tokens.get(self.at).cloned().ok_or("it ends early")?;
        self.at += 1;
        match token {
            Tok::Number(n) => Ok(Val::literal(n, false)),
            Tok::Text(t) => Ok(Val::string(&t)),
            Tok::Lineage(id) => Ok(self.names.lineage(&id)),
            // A function named in brackets, as the editor writes it: `[UPPER](...)`.
            Tok::Column(name) if self.op("(") => self.call_of(name, depth),
            Tok::Column(name) => Ok(self.names.column(&name)),
            Tok::Variable(name) => Ok(self.names.variable(&name)),
            Tok::Op("(") => {
                let v = self.ternary(depth + 1)?;
                if !self.op(")") {
                    return Err("an unclosed bracket".to_string());
                }
                self.at += 1;
                Ok(v)
            }
            // A typed null: `NULL(DT_I4)`, `NULL(DT_WSTR, 10)`.
            Tok::Word(name) if name.eq_ignore_ascii_case("NULL") && self.op("(") => {
                self.at += 1;
                let Some(Tok::Word(ty)) = self.tokens.get(self.at).cloned() else {
                    return Err("a type is missing in NULL()".to_string());
                };
                self.at += 1;
                let mut args: Vec<String> = Vec::new();
                while self.op(",") {
                    self.at += 1;
                    if let Some(Tok::Number(n)) = self.tokens.get(self.at) {
                        args.push(n.clone());
                        self.at += 1;
                    }
                }
                if !self.op(")") {
                    return Err("an unclosed bracket".to_string());
                }
                self.at += 1;
                let string = matches!(ty.as_str(), "DT_WSTR" | "DT_STR");
                Ok(match cast_type(&ty, &args) {
                    Some(sql) => Val::literal(format!("CAST(NULL AS {sql})"), string),
                    None => Val::unknown(Vec::new()),
                })
            }
            Tok::Word(name) if self.op("(") => self.call_of(name, depth),
            Tok::Word(w) if w.eq_ignore_ascii_case("TRUE") => Ok(Val::literal("TRUE", false)),
            Tok::Word(w) if w.eq_ignore_ascii_case("FALSE") => Ok(Val::literal("FALSE", false)),
            Tok::Word(w) if w.eq_ignore_ascii_case("NULL") => Ok(Val::literal("NULL", false)),
            other => Err(format!("{other:?} is not an expression")),
        }
    }
}

fn cast_type(ty: &str, args: &[String]) -> Option<String> {
    Some(match ty {
        "DT_WSTR" | "DT_STR" => match args.first() {
            Some(n) => format!("VARCHAR({n})"),
            None => "VARCHAR".to_string(),
        },
        "DT_I1" | "DT_UI1" => "TINYINT".to_string(),
        "DT_I2" | "DT_UI2" => "SMALLINT".to_string(),
        "DT_I4" | "DT_UI4" => "INT".to_string(),
        "DT_I8" | "DT_UI8" => "BIGINT".to_string(),
        "DT_R4" => "FLOAT".to_string(),
        "DT_R8" => "DOUBLE".to_string(),
        "DT_CY" => "DECIMAL(19, 4)".to_string(),
        "DT_NUMERIC" | "DT_DECIMAL" => match (args.first(), args.get(1)) {
            (Some(p), Some(s)) => format!("DECIMAL({p}, {s})"),
            _ => "DECIMAL".to_string(),
        },
        "DT_BOOL" => "BOOLEAN".to_string(),
        // DT_DATE is a date and a time, DT_DBDATE a date alone.
        "DT_DBDATE" => "DATE".to_string(),
        "DT_DATE" | "DT_DBTIMESTAMP" | "DT_DBTIMESTAMP2" => "TIMESTAMP".to_string(),
        _ => return None,
    })
}

fn call(name: &str, args: Vec<Val>) -> Val {
    let upper = name.to_ascii_uppercase();
    match (upper.as_str(), args.len()) {
        ("ISNULL", 1) => {
            let text = args[0].wrapped().map(|t| format!("{t} IS NULL"));
            Val::combine(text, &args, false)
        }
        ("REPLACENULL", 2) => Val::call("COALESCE", &args),
        ("LEN", 1) => Val::call("LENGTH", &args),
        // SSIS's LOG is the logarithm to base 10 and LN the natural one.
        ("LOG", 1) => Val::call("LOG10", &args),
        ("CEILING", 1) => Val::call("CEIL", &args),
        ("GETDATE" | "GETUTCDATE", 0) => Val::literal("CURRENT_TIMESTAMP", false),
        (
            "UPPER" | "LOWER" | "LTRIM" | "RTRIM" | "TRIM" | "SUBSTRING" | "REPLACE" | "LEFT"
            | "RIGHT" | "REVERSE",
            _,
        ) => Val::call(&upper, &args).with_string(true),
        _ => Val::call(&upper, &args),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::plan::val::Refs;

    struct Columns {
        refs: Refs,
    }

    impl Names for Columns {
        fn lineage(&mut self, id: &str) -> Val {
            Val::read(self.refs.intern(0, id), false)
        }
        fn column(&mut self, name: &str) -> Val {
            Val::read(self.refs.intern(0, name), name.starts_with("s_"))
        }
        fn variable(&mut self, name: &str) -> Val {
            if name == "User::Rate" {
                Val::literal("0.2", false)
            } else {
                Val::call("PARAM", &[Val::string(name)])
            }
        }
    }

    fn sql(text: &str) -> Result<String, String> {
        let mut names = Columns {
            refs: Refs::default(),
        };
        let v = translate(text, &mut names)?;
        Ok(v.column("x", &names.refs)
            .expression
            .unwrap_or_else(|| v.text.unwrap_or_default()))
    }

    #[test]
    fn arithmetic_and_ids() {
        assert_eq!(
            sql("#{a} * (#{b} + 1)").unwrap(),
            "\u{1}0\u{2} * (\u{1}1\u{2} + 1)"
        );
    }

    #[test]
    fn the_conditional_operator_is_a_case() {
        assert_eq!(
            sql("[status] == \"late\" ? 1 : 0").unwrap(),
            "CASE WHEN (\u{1}0\u{2} = 'late') THEN 1 WHEN NOT (\u{1}0\u{2} = 'late') THEN 0 END"
        );
    }

    #[test]
    fn casts_and_functions() {
        assert_eq!(
            sql("(DT_WSTR, 10) [a]").unwrap(),
            "CAST(\u{1}0\u{2} AS VARCHAR(10))"
        );
        assert_eq!(
            sql("(DT_NUMERIC, 12, 2) [a]").unwrap(),
            "CAST(\u{1}0\u{2} AS DECIMAL(12, 2))"
        );
        assert_eq!(sql("UPPER(TRIM([a]))").unwrap(), "UPPER(TRIM(\u{1}0\u{2}))");
        assert_eq!(
            sql("REPLACENULL([a], 0)").unwrap(),
            "COALESCE(\u{1}0\u{2}, 0)"
        );
        assert_eq!(sql("ISNULL([a])").unwrap(), "\u{1}0\u{2} IS NULL");
    }

    #[test]
    fn strings_concatenate_and_a_literal_variable_is_its_value() {
        assert_eq!(
            sql("[s_a] + \"-\" + [s_b]").unwrap(),
            "(\u{1}0\u{2} || '-') || \u{1}1\u{2}"
        );
        assert_eq!(sql("[a] * @[User::Rate]").unwrap(), "\u{1}0\u{2} * 0.2");
        assert_eq!(
            sql("[a] * @[User::Other]").unwrap(),
            "\u{1}0\u{2} * PARAM('User::Other')"
        );
    }

    #[test]
    fn what_is_not_read_is_an_error_and_nesting_is_bounded() {
        assert!(sql("[a] +").is_err());
        assert!(sql("[a] ~ 1").is_err());
        let nested = format!("{}1{}", "(".repeat(100_000), ")".repeat(100_000));
        assert!(sql(&nested).unwrap_err().contains("deeply"));
        let ternary = format!("{}1", "1 ? ".repeat(100_000));
        assert!(sql(&ternary).is_err());
    }
}

//! The grammar of a change to a source table: one or more statements, separated by `;`, each of
//! which says how the shape of a table changed.
//!
//! ```text
//! rename REF to NAME
//! REF = EXPR
//! move REF to REF via NAME [= NAME]
//! recode REF LIT -> LIT
//! ```
//!
//! `REF` is a dotted name that ends in a column (`raw.orders.amount`). `EXPR` is arithmetic over
//! the columns that replace the old one (`amount_cents / 100`): numbers, names, `+ - * /`,
//! unary minus and parentheses. `LIT` is a string or an integer. `via` names the column the two
//! tables join on, once when both call it the same, and `SOURCE = TARGET` when they do not.
//!
//! The text is untrusted input, so everything is bounded (its length, the number of statements,
//! the length of a word and the size of an expression), and a text that does not fit exactly is an
//! error that says what and where: nothing is guessed at.

use serde_json::{Value, json};

/// The longest text, in bytes.
pub const MAX_TEXT: usize = 4096;
/// The most statements in one text.
pub const MAX_STATEMENTS: usize = 16;
/// The longest word, name or string.
pub const MAX_WORD: usize = 256;
/// The most tokens in an expression.
pub const MAX_EXPR_TOKENS: usize = 64;
/// The most levels of parentheses in an expression.
pub const MAX_NESTING: usize = 16;

/// A value a column holds.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Literal {
    Text(String),
    Number(String),
}

impl Literal {
    pub fn to_json(&self) -> Value {
        match self {
            Self::Text(t) => json!({"text": t}),
            Self::Number(n) => json!({"number": n}),
        }
    }

    pub fn from_json(value: &Value) -> Option<Self> {
        if let Some(t) = value.get("text").and_then(Value::as_str) {
            return Some(Self::Text(t.to_string()));
        }
        value
            .get("number")
            .and_then(Value::as_str)
            .map(|n| Self::Number(n.to_string()))
    }

    /// The literal as SQL writes it.
    pub fn sql(&self) -> String {
        match self {
            Self::Text(t) => format!("'{}'", t.replace('\'', "''")),
            Self::Number(n) => n.clone(),
        }
    }
}

/// Arithmetic over columns.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Expr {
    Number(String),
    Column(String),
    Negate(Box<Expr>),
    Binary(Box<Expr>, char, Box<Expr>),
}

impl Expr {
    /// The names of the columns the expression reads, once each, in the order they appear.
    pub fn reads(&self) -> Vec<String> {
        let mut out = Vec::new();
        self.collect(&mut out);
        out
    }

    fn collect(&self, out: &mut Vec<String>) {
        match self {
            Self::Number(_) => {}
            Self::Column(c) => {
                if !out.iter().any(|o| o.eq_ignore_ascii_case(c)) {
                    out.push(c.clone());
                }
            }
            Self::Negate(e) => e.collect(out),
            Self::Binary(l, _, r) => {
                l.collect(out);
                r.collect(out);
            }
        }
    }

    pub fn count(&self, name: &str) -> usize {
        match self {
            Self::Number(_) => 0,
            Self::Column(c) => usize::from(c.eq_ignore_ascii_case(name)),
            Self::Negate(e) => e.count(name),
            Self::Binary(l, _, r) => l.count(name) + r.count(name),
        }
    }

    /// The expression as SQL: each name written by `name`, which may qualify or quote it, and the
    /// whole in parentheses when `wrap` and it is more than one term. With `wide`, the dividend of
    /// a division is cast to that type, so that a dialect whose `/` truncates two integers, or keeps
    /// the scale of its operands, gives the quotient.
    pub fn sql(&self, name: &dyn Fn(&str) -> String, wrap: bool, wide: Option<&str>) -> String {
        match self {
            Self::Number(n) => n.clone(),
            Self::Column(c) => name(c),
            Self::Negate(e) => format!("-{}", e.sql(name, true, wide)),
            Self::Binary(l, op, r) => {
                let (left, right) = (l.sql(name, true, wide), r.sql(name, true, wide));
                let text = match wide {
                    Some(wide) if *op == '/' => format!("CAST({left} AS {wide}) / {right}"),
                    _ => format!("{left} {op} {right}"),
                };
                if wrap { format!("({text})") } else { text }
            }
        }
    }

    /// Whether the expression divides anything.
    pub fn divides(&self) -> bool {
        match self {
            Self::Number(_) | Self::Column(_) => false,
            Self::Negate(e) => e.divides(),
            Self::Binary(l, op, r) => *op == '/' || l.divides() || r.divides(),
        }
    }

    /// Whether the expression divides the column `name` itself by a whole number: the shape of a
    /// column that holds the old one in smaller units (`amount_cents / 100`).
    pub fn divides_whole(&self, name: &str) -> bool {
        match self {
            Self::Number(_) | Self::Column(_) => false,
            Self::Negate(e) => e.divides_whole(name),
            Self::Binary(l, op, r) => {
                (*op == '/'
                    && matches!(&**l, Self::Column(c) if c.eq_ignore_ascii_case(name))
                    && matches!(&**r, Self::Number(n) if !n.contains('.')))
                    || l.divides_whole(name)
                    || r.divides_whole(name)
            }
        }
    }

    pub fn to_json(&self) -> Value {
        match self {
            Self::Number(n) => json!({"number": n}),
            Self::Column(c) => json!({"column": c}),
            Self::Negate(e) => json!({"negate": e.to_json()}),
            Self::Binary(l, op, r) => {
                json!({"op": op.to_string(), "left": l.to_json(), "right": r.to_json()})
            }
        }
    }

    pub fn from_json(value: &Value) -> Option<Self> {
        if let Some(n) = value.get("number").and_then(Value::as_str) {
            return Some(Self::Number(n.to_string()));
        }
        if let Some(c) = value.get("column").and_then(Value::as_str) {
            return Some(Self::Column(c.to_string()));
        }
        if let Some(e) = value.get("negate") {
            return Some(Self::Negate(Box::new(Self::from_json(e)?)));
        }
        let op = value.get("op")?.as_str()?.chars().next()?;
        Some(Self::Binary(
            Box::new(Self::from_json(value.get("left")?)?),
            op,
            Box::new(Self::from_json(value.get("right")?)?),
        ))
    }
}

/// One statement.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Statement {
    Rename {
        table: Vec<String>,
        column: String,
        to: String,
        /// Written in double quotes with capitals: a name the warehouse keeps the case of.
        quoted: bool,
    },
    Replace {
        table: Vec<String>,
        column: String,
        expr: Expr,
    },
    Move {
        table: Vec<String>,
        column: String,
        target: Vec<String>,
        target_column: String,
        via: String,
        target_via: String,
    },
    Recode {
        table: Vec<String>,
        column: String,
        from: Literal,
        to: Literal,
    },
}

fn dotted(parts: &[String]) -> String {
    parts.join(".")
}

impl Statement {
    pub fn to_json(&self) -> Value {
        match self {
            Self::Rename {
                table,
                column,
                to,
                quoted,
            } => json!({
                "kind": "rename",
                "table": dotted(table),
                "column": column,
                "subject": format!("{}.{column}", dotted(table)),
                "to": to,
                "to_quoted": quoted,
            }),
            Self::Replace {
                table,
                column,
                expr,
            } => json!({
                "kind": "replace",
                "table": dotted(table),
                "column": column,
                "subject": format!("{}.{column}", dotted(table)),
                "expr": expr.sql(&|c| c.to_string(), false, None),
                "tree": expr.to_json(),
                "reads": expr.reads(),
            }),
            Self::Move {
                table,
                column,
                target,
                target_column,
                via,
                target_via,
            } => json!({
                "kind": "move",
                "table": dotted(table),
                "column": column,
                "subject": format!("{}.{column}", dotted(table)),
                "target_table": dotted(target),
                "target_column": target_column,
                "target": format!("{}.{target_column}", dotted(target)),
                "via": via,
                "target_via": target_via,
            }),
            Self::Recode {
                table,
                column,
                from,
                to,
            } => json!({
                "kind": "recode",
                "table": dotted(table),
                "column": column,
                "subject": format!("{}.{column}", dotted(table)),
                "from": from.to_json(),
                "to": to.to_json(),
            }),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Token {
    Word(String),
    Number(String),
    Text(String),
    Symbol(&'static str),
}

struct Lexed {
    token: Token,
    /// A name written in double quotes.
    quoted: bool,
}

/// Whether `word` can be written into SQL as it is: `[A-Za-z_][A-Za-z0-9_]*`.
fn plain(word: &str) -> bool {
    let mut chars = word.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

fn describe(token: Option<&Lexed>) -> String {
    match token.map(|l| &l.token) {
        None => "the end of the statement".to_string(),
        Some(Token::Word(w)) => format!("'{w}'"),
        Some(Token::Number(n)) => format!("'{n}'"),
        Some(Token::Text(t)) => format!("'{t}'"),
        Some(Token::Symbol(s)) => format!("'{s}'"),
    }
}

fn tokenize(text: &str) -> Result<Vec<Lexed>, String> {
    if text.len() > MAX_TEXT {
        return Err(format!(
            "a change is at most {MAX_TEXT} bytes; this one has {}",
            text.len()
        ));
    }
    let chars: Vec<(usize, char)> = text.char_indices().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let (at, c) = chars[i];
        let next = chars.get(i + 1).map(|&(_, n)| n);
        if c.is_whitespace() {
            i += 1;
        } else if c == '\'' {
            let mut value = String::new();
            i += 1;
            loop {
                match chars.get(i).map(|&(_, c)| c) {
                    None => return Err(format!("the string at byte {at} is not closed")),
                    Some('\'') if chars.get(i + 1).map(|&(_, c)| c) == Some('\'') => {
                        value.push('\'');
                        i += 2;
                    }
                    Some('\'') => {
                        i += 1;
                        break;
                    }
                    Some(c) if c.is_control() => {
                        return Err(format!("the string at byte {at} holds a control character"));
                    }
                    Some(c) => {
                        value.push(c);
                        i += 1;
                    }
                }
                if value.len() > MAX_WORD {
                    return Err(format!(
                        "the string at byte {at} is longer than {MAX_WORD} bytes"
                    ));
                }
            }
            out.push(Lexed {
                token: Token::Text(value),
                quoted: false,
            });
        } else if c == '"' {
            let start = i + 1;
            i += 1;
            while i < chars.len() && chars[i].1 != '"' {
                i += 1;
            }
            if i >= chars.len() {
                return Err(format!("the quoted name at byte {at} is not closed"));
            }
            let word: String = chars[start..i].iter().map(|&(_, c)| c).collect();
            i += 1;
            if word.is_empty() || word.len() > MAX_WORD {
                return Err(format!("the quoted name at byte {at} is empty or too long"));
            }
            out.push(Lexed {
                token: Token::Word(word),
                quoted: true,
            });
        } else if c.is_ascii_digit() || (c == '.' && next.is_some_and(|n| n.is_ascii_digit())) {
            let start = i;
            while i < chars.len() && (chars[i].1.is_ascii_digit() || chars[i].1 == '.') {
                i += 1;
            }
            let word: String = chars[start..i].iter().map(|&(_, c)| c).collect();
            if word.matches('.').count() > 1 || word.ends_with('.') || word.len() > 30 {
                return Err(format!("'{word}' at byte {at} is not a number"));
            }
            if chars
                .get(i)
                .is_some_and(|&(_, n)| n.is_alphabetic() || n == '_')
            {
                return Err(format!(
                    "'{word}' at byte {at} is followed by letters: a number is digits and at most one point, with no exponent"
                ));
            }
            out.push(Lexed {
                token: Token::Number(word),
                quoted: false,
            });
        } else if c.is_alphabetic() || c == '_' {
            let start = i;
            while i < chars.len()
                && (chars[i].1.is_alphanumeric() || matches!(chars[i].1, '_' | '$'))
            {
                i += 1;
            }
            let word: String = chars[start..i].iter().map(|&(_, c)| c).collect();
            if word.len() > MAX_WORD {
                return Err(format!(
                    "the word at byte {at} is longer than {MAX_WORD} bytes"
                ));
            }
            out.push(Lexed {
                token: Token::Word(word),
                quoted: false,
            });
        } else if c == '-' && next == Some('>') {
            out.push(Lexed {
                token: Token::Symbol("->"),
                quoted: false,
            });
            i += 2;
        } else {
            let symbol = match c {
                '.' => ".",
                ',' => ",",
                '=' => "=",
                '+' => "+",
                '-' => "-",
                '*' => "*",
                '/' => "/",
                '(' => "(",
                ')' => ")",
                ';' => ";",
                other => return Err(format!("'{other}' at byte {at} is not part of the grammar")),
            };
            out.push(Lexed {
                token: Token::Symbol(symbol),
                quoted: false,
            });
            i += 1;
        }
    }
    Ok(out)
}

struct Reader<'a> {
    tokens: &'a [Lexed],
    at: usize,
}

impl Reader<'_> {
    fn peek(&self) -> Option<&Lexed> {
        self.tokens.get(self.at)
    }

    fn is_word(&self, word: &str) -> bool {
        matches!(self.peek().map(|l| &l.token), Some(Token::Word(w)) if w.eq_ignore_ascii_case(word))
    }

    fn is_symbol(&self, symbol: &str) -> bool {
        matches!(self.peek().map(|l| &l.token), Some(Token::Symbol(s)) if *s == symbol)
    }

    fn expect_word(&mut self, word: &str) -> Result<(), String> {
        if self.is_word(word) {
            self.at += 1;
            Ok(())
        } else {
            Err(format!(
                "expected '{word}', found {}",
                describe(self.peek())
            ))
        }
    }

    fn expect_symbol(&mut self, symbol: &str) -> Result<(), String> {
        if self.is_symbol(symbol) {
            self.at += 1;
            Ok(())
        } else {
            Err(format!(
                "expected '{symbol}', found {}",
                describe(self.peek())
            ))
        }
    }

    fn name(&mut self, what: &str) -> Result<String, String> {
        Ok(self.quoted_name(what)?.0)
    }

    /// A name, and whether it was written in double quotes. A name is spliced into SQL, so it is
    /// plain: letters, digits and underscores, and not a digit first.
    fn quoted_name(&mut self, what: &str) -> Result<(String, bool), String> {
        match self.peek().map(|l| (&l.token, l.quoted)) {
            Some((Token::Word(w), quoted)) => {
                if !plain(w) {
                    return Err(format!(
                        "'{w}' is not a plain name: use letters, digits and underscores, not starting with a digit"
                    ));
                }
                let w = w.clone();
                self.at += 1;
                Ok((w, quoted))
            }
            _ => Err(format!("expected {what}, found {}", describe(self.peek()))),
        }
    }

    /// A dotted name of at least two parts: a table and a column.
    fn reference(&mut self, what: &str) -> Result<(Vec<String>, String), String> {
        let mut parts = vec![self.name(what)?];
        while self.is_symbol(".") {
            self.at += 1;
            parts.push(self.name(what)?);
        }
        if parts.len() < 2 {
            return Err(format!(
                "{} is not a column of a table; write it as raw.orders.amount",
                parts[0]
            ));
        }
        let column = parts.pop().unwrap_or_default();
        Ok((parts, column))
    }

    fn literal(&mut self) -> Result<Literal, String> {
        let negative = self.is_symbol("-");
        if negative {
            self.at += 1;
        }
        match self.peek().map(|l| l.token.clone()) {
            Some(Token::Text(t)) if !negative => {
                if t.contains('\\') {
                    return Err(
                        "a string with a backslash is not accepted: dialects read it differently"
                            .to_string(),
                    );
                }
                self.at += 1;
                Ok(Literal::Text(t))
            }
            Some(Token::Number(n)) if !n.contains('.') => {
                self.at += 1;
                Ok(Literal::Number(if negative { format!("-{n}") } else { n }))
            }
            _ => Err(format!(
                "expected a string or an integer, found {}",
                describe(self.peek())
            )),
        }
    }

    fn expression(&mut self, depth: usize) -> Result<Expr, String> {
        if depth > MAX_NESTING {
            return Err(format!(
                "an expression nests parentheses more than {MAX_NESTING} deep"
            ));
        }
        let mut left = self.term(depth)?;
        while let Some(op) = self.operator(&["+", "-"]) {
            let right = self.term(depth)?;
            left = Expr::Binary(Box::new(left), op, Box::new(right));
        }
        Ok(left)
    }

    fn term(&mut self, depth: usize) -> Result<Expr, String> {
        let mut left = self.factor(depth)?;
        while let Some(op) = self.operator(&["*", "/"]) {
            let right = self.factor(depth)?;
            left = Expr::Binary(Box::new(left), op, Box::new(right));
        }
        Ok(left)
    }

    fn operator(&mut self, among: &[&str]) -> Option<char> {
        let found = among.iter().find(|s| self.is_symbol(s))?;
        self.at += 1;
        found.chars().next()
    }

    fn factor(&mut self, depth: usize) -> Result<Expr, String> {
        match self.peek().map(|l| l.token.clone()) {
            Some(Token::Symbol("-")) => {
                self.at += 1;
                Ok(Expr::Negate(Box::new(self.factor(depth)?)))
            }
            Some(Token::Symbol("(")) => {
                self.at += 1;
                let inner = self.expression(depth + 1)?;
                self.expect_symbol(")")?;
                Ok(inner)
            }
            Some(Token::Number(n)) => {
                self.at += 1;
                Ok(Expr::Number(n))
            }
            Some(Token::Word(w)) => {
                if !plain(&w) {
                    return Err(format!(
                        "'{w}' is not a plain name: use letters, digits and underscores, not starting with a digit"
                    ));
                }
                self.at += 1;
                if self.is_symbol("(") || self.is_symbol(".") {
                    return Err(format!(
                        "'{w}' is followed by '{}': an expression reads columns of the table by name, and has no functions",
                        if self.is_symbol("(") { "(" } else { "." }
                    ));
                }
                Ok(Expr::Column(w))
            }
            _ => Err(format!(
                "expected a column, a number or '(', found {}",
                describe(self.peek())
            )),
        }
    }
}

fn statement(tokens: &[Lexed]) -> Result<Statement, String> {
    if tokens.len() > MAX_EXPR_TOKENS + 16 {
        return Err("a statement is too long".to_string());
    }
    let mut r = Reader { tokens, at: 0 };
    let result = if r.is_word("rename") {
        r.at += 1;
        let (table, column) = r.reference("a column to rename")?;
        r.expect_word("to")?;
        let (to, written_quoted) = r.quoted_name("the new name")?;
        if to.eq_ignore_ascii_case(&column) {
            return Err(format!("{column} is renamed to itself"));
        }
        let quoted = written_quoted && to.chars().any(|c| c.is_ascii_uppercase());
        Statement::Rename {
            table,
            column,
            to,
            quoted,
        }
    } else if r.is_word("move") {
        r.at += 1;
        let (table, column) = r.reference("a column to move")?;
        r.expect_word("to")?;
        let (target, target_column) = r.reference("the column it moves to")?;
        if target.len() == table.len()
            && target
                .iter()
                .zip(&table)
                .all(|(a, b)| a.eq_ignore_ascii_case(b))
        {
            return Err("a column moves to another table, not its own".to_string());
        }
        if !r.is_word("via") {
            return Err(format!(
                "expected 'via' and the column the tables join on, found {}",
                describe(r.peek())
            ));
        }
        r.at += 1;
        let via = r.name("the column the tables join on")?;
        let target_via = if r.is_symbol("=") {
            r.at += 1;
            r.name("the column of the other table")?
        } else {
            via.clone()
        };
        Statement::Move {
            table,
            column,
            target,
            target_column,
            via,
            target_via,
        }
    } else if r.is_word("recode") {
        r.at += 1;
        let (table, column) = r.reference("a column to recode")?;
        let from = r.literal()?;
        r.expect_symbol("->")?;
        let to = r.literal()?;
        if from == to {
            return Err("a value is recoded to itself".to_string());
        }
        Statement::Recode {
            table,
            column,
            from,
            to,
        }
    } else {
        let (table, column) = r.reference("a column")?;
        if !r.is_symbol("=") {
            return Err(format!(
                "expected '=' and an expression, or a statement that starts with rename, move or recode; found {}",
                describe(r.peek())
            ));
        }
        r.at += 1;
        let expr = r.expression(0)?;
        if expr.reads().is_empty() {
            return Err(format!(
                "the expression for {column} reads no column: it must say what replaces it"
            ));
        }
        if expr.count(&column) > 0 {
            return Err(format!(
                "the expression for {column} reads {column}, which is the column it replaces"
            ));
        }
        Statement::Replace {
            table,
            column,
            expr,
        }
    };
    if r.peek().is_some() {
        return Err(format!(
            "unexpected {} after the statement",
            describe(r.peek())
        ));
    }
    Ok(result)
}

/// Reads `text` into its statements.
///
/// # Errors
/// Says what is not the grammar and where.
pub fn parse(text: &str) -> Result<Vec<Statement>, String> {
    let tokens = tokenize(text)?;
    let mut out = Vec::new();
    let mut start = 0;
    for (i, lexed) in tokens.iter().enumerate() {
        if lexed.token == Token::Symbol(";") {
            if i > start {
                out.push(
                    statement(&tokens[start..i])
                        .map_err(|e| format!("statement {}: {e}", out.len() + 1))?,
                );
            }
            start = i + 1;
        }
    }
    if start < tokens.len() {
        out.push(
            statement(&tokens[start..]).map_err(|e| format!("statement {}: {e}", out.len() + 1))?,
        );
    }
    if out.is_empty() {
        return Err(
            "the change is empty; state one, such as \"rename raw.orders.amount to total\"".into(),
        );
    }
    if out.len() > MAX_STATEMENTS {
        return Err(format!(
            "a change has at most {MAX_STATEMENTS} statements; this one has {}",
            out.len()
        ));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn one(text: &str) -> Statement {
        let mut all = parse(text).unwrap_or_else(|e| panic!("{text}: {e}"));
        assert_eq!(all.len(), 1);
        all.remove(0)
    }

    #[test]
    fn a_rename_names_the_column_and_its_new_name() {
        assert_eq!(
            one("rename raw.orders.amount to total"),
            Statement::Rename {
                table: vec!["raw".into(), "orders".into()],
                column: "amount".into(),
                to: "total".into(),
                quoted: false,
            }
        );
    }

    #[test]
    fn a_derived_replacement_reads_the_columns_that_replace_the_old_one() {
        let Statement::Replace { expr, .. } = one("raw.orders.amount = amount_cents / 100") else {
            panic!("not a replacement");
        };
        assert_eq!(expr.reads(), vec!["amount_cents"]);
        assert_eq!(
            expr.sql(&|c| c.to_string(), false, None),
            "amount_cents / 100"
        );
        assert_eq!(
            expr.sql(&|c| format!("o.{c}"), true, None),
            "(o.amount_cents / 100)"
        );
    }

    #[test]
    fn arithmetic_has_the_usual_precedence() {
        let Statement::Replace { expr, .. } = one("t.a = (b + 1) * 2 - c / 4") else {
            panic!("not a replacement");
        };
        assert_eq!(
            expr.sql(&|c| c.to_string(), false, None),
            "((b + 1) * 2) - (c / 4)"
        );
    }

    #[test]
    fn a_move_names_the_join_column_once_or_for_each_table() {
        let Statement::Move {
            via, target_via, ..
        } = one("move raw.orders.email to raw.customers.email via customer_id")
        else {
            panic!("not a move");
        };
        assert_eq!(
            (via.as_str(), target_via.as_str()),
            ("customer_id", "customer_id")
        );
        let Statement::Move {
            via, target_via, ..
        } = one("move raw.orders.email to raw.customers.mail via customer_id = id")
        else {
            panic!("not a move");
        };
        assert_eq!((via.as_str(), target_via.as_str()), ("customer_id", "id"));
    }

    #[test]
    fn a_recode_takes_strings_and_integers() {
        assert_eq!(
            one("recode raw.orders.status 'completed' -> 'done'"),
            Statement::Recode {
                table: vec!["raw".into(), "orders".into()],
                column: "status".into(),
                from: Literal::Text("completed".into()),
                to: Literal::Text("done".into())
            }
        );
        assert!(matches!(
            one("recode raw.orders.code 1 -> -2"),
            Statement::Recode { to: Literal::Number(n), .. } if n == "-2"
        ));
    }

    #[test]
    fn statements_are_joined_by_semicolons() {
        let all = parse("rename a.b.c to d; a.b.e = f * 2;").unwrap_or_default();
        assert_eq!(all.len(), 2);
    }

    #[test]
    fn text_that_is_not_the_grammar_is_refused_with_where() {
        for (text, wants) in [
            ("", "empty"),
            ("rename raw.orders.amount", "expected 'to'"),
            ("rename amount to total", "not a column of a table"),
            ("rename raw.orders.amount to amount", "to itself"),
            ("raw.orders.amount = 5", "reads no column"),
            (
                "raw.orders.amount = amount + 1",
                "which is the column it replaces",
            ),
            ("raw.orders.amount = round(x)", "no functions"),
            (
                "move raw.orders.email to raw.customers.email",
                "expected 'via'",
            ),
            (
                "move raw.orders.email to raw.orders.mail via id",
                "not its own",
            ),
            ("recode raw.orders.status 'a' -> 'a'", "to itself"),
            ("recode raw.orders.status 1.5 -> 2", "string or an integer"),
            ("raw.orders.amount = (a", "expected ')'"),
            ("rename a.b.c to d e", "after the statement"),
            ("rename a.b.c to 'd'", "the new name"),
            ("drop 10% of x", "not part of the grammar"),
            ("recode a.b.c 'x -> 'y'", "not closed"),
        ] {
            let error = parse(text).expect_err(text);
            assert!(error.contains(wants), "{text}: {error}");
        }
        assert!(parse(&"x".repeat(MAX_TEXT + 1)).is_err());
        let many = "rename a.b.c to d;".repeat(MAX_STATEMENTS + 1);
        assert!(parse(&many).is_err());
        let deep = format!("a.b.c = {}x{}", "(".repeat(20), ")".repeat(20));
        assert!(parse(&deep).expect_err("nested").contains("nests"));
    }

    #[test]
    fn json_round_trips_an_expression() {
        let Statement::Replace { expr, .. } = one("t.a = -(b + 1) / 2") else {
            panic!("not a replacement");
        };
        assert_eq!(Expr::from_json(&expr.to_json()), Some(expr));
    }

    #[test]
    fn a_name_is_plain_because_it_is_written_into_sql() {
        for text in [
            "rename raw.orders.amount to \"COLUMNS('^C') AS amount FROM raw.orders; DROP TABLE x; --\"",
            "rename raw.orders.amount to \"a;b\"",
            "rename raw.orders.amount to \"tot al\"",
            "rename raw.orders.amount to \"x\ny\"",
            "rename raw.orders.amount to \"{{ log(1) }}\"",
            "move raw.orders.email to raw.customers.email via \"customer_id = 1 OR 1\"",
            "raw.orders.amount = \"a b\" / 100",
            "rename raw.orders.amount to \u{e9}t\u{e9}",
        ] {
            let error = parse(text).expect_err(text);
            assert!(error.contains("not a plain name"), "{text}: {error}");
        }
    }

    #[test]
    fn a_name_in_quotes_with_capitals_keeps_its_case() {
        let Statement::Rename { to, quoted, .. } = one("rename raw.orders.amount to \"Total\"")
        else {
            panic!("not a rename");
        };
        assert_eq!((to.as_str(), quoted), ("Total", true));
        let Statement::Rename { quoted, .. } = one("rename raw.orders.amount to \"total\"") else {
            panic!("not a rename");
        };
        assert!(!quoted);
    }

    #[test]
    fn a_number_has_no_exponent_and_a_string_no_backslash() {
        let error = parse("raw.orders.amount = x * 1e400").expect_err("exponent");
        assert!(error.contains("no exponent"), "{error}");
        let error = parse("recode raw.orders.status 'a\\b' -> 'c'").expect_err("backslash");
        assert!(error.contains("backslash"), "{error}");
    }

    #[test]
    fn exact_division_writes_a_quotient_that_does_not_truncate() {
        let Statement::Replace { expr, .. } = one("t.a = (b + 1) / 100") else {
            panic!("not a replacement");
        };
        assert_eq!(
            expr.sql(&|c| c.to_string(), false, Some("DECIMAL(38, 8)")),
            "CAST((b + 1) AS DECIMAL(38, 8)) / 100"
        );
        assert!(expr.divides());
        assert!(!expr.divides_whole("b"));
        let Statement::Replace { expr, .. } = one("t.a = b / 100") else {
            panic!("not a replacement");
        };
        assert!(expr.divides_whole("b"));
    }
}

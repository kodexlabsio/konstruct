//! The grammar of an intervention: one or more statements, separated by `;`, each of which says
//! how to change the raw data of a twin.
//!
//! ```text
//! REF *= N [for P%] [where C]        REF += N        REF -= N        REF = N
//! drop P% of REF [where C]
//! REF: 'a' -> 'b' [for P%] [where C]
//! shift REF (+|-)N unit [for P%] [where C]
//! add P% rows to REF [like C | where C]
//! ```
//!
//! A condition `C` is `column op value` joined by `and`, where `op` is `=`, `!=`, `<>`, `<`,
//! `<=`, `>`, `>=`, `in (v, ...)`, `is null` or `is not null`. A reference `REF` is whatever the
//! caller resolves to a table or a column; this module only reads its words. Everything here is
//! bounded, because the text is untrusted input: its length, the number of statements and
//! conditions, the length of a word and of a list. A text that does not fit the grammar exactly
//! is an error that says where, and nothing is guessed at.

use serde_json::{Value, json};

/// The longest text of an intervention, in bytes.
pub const MAX_TEXT: usize = 4096;
/// The most statements in one text.
pub const MAX_STATEMENTS: usize = 16;
/// The most conditions in one `where`.
pub const MAX_CONDITIONS: usize = 16;
/// The longest word, name or string.
pub const MAX_WORD: usize = 256;
/// The most values in one `in (...)`.
pub const MAX_LIST: usize = 64;
/// The most digits of a number.
const MAX_DIGITS: usize = 30;
/// The most decimals of a number.
const MAX_DECIMALS: u32 = 18;

/// A decimal number, exactly: `mantissa / 10^scale`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Dec {
    pub mantissa: i128,
    pub scale: u32,
}

impl Dec {
    /// The value as a float, for a column that is one.
    pub fn float(self) -> f64 {
        self.mantissa as f64 / 10f64.powi(self.scale as i32)
    }

    /// The same value with `scale` decimals, when that loses none.
    pub fn at(self, scale: u32) -> Option<i128> {
        if scale >= self.scale {
            self.mantissa
                .checked_mul(10i128.checked_pow(scale - self.scale)?)
        } else {
            let divisor = 10i128.checked_pow(self.scale - scale)?;
            (self.mantissa % divisor == 0).then(|| self.mantissa / divisor)
        }
    }

    fn text(self) -> String {
        if self.scale == 0 {
            return self.mantissa.to_string();
        }
        let sign = if self.mantissa < 0 { "-" } else { "" };
        let digits = format!(
            "{:0>width$}",
            self.mantissa.unsigned_abs(),
            width = self.scale as usize + 1
        );
        let at = digits.len() - self.scale as usize;
        format!("{sign}{}.{}", &digits[..at], &digits[at..])
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Literal {
    Number(Dec),
    Text(String),
    Bool(bool),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Cmp {
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Test {
    Compare(Cmp, Literal),
    In(Vec<Literal>),
    IsNull(bool),
}

#[derive(Clone, Debug, PartialEq)]
pub struct Condition {
    pub column: String,
    pub test: Test,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Arith {
    Mul,
    Add,
    Sub,
    Set,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unit {
    Seconds,
    Minutes,
    Hours,
    Days,
    Weeks,
}

impl Unit {
    pub fn seconds(self) -> i64 {
        match self {
            Unit::Seconds => 1,
            Unit::Minutes => 60,
            Unit::Hours => 3_600,
            Unit::Days => 86_400,
            Unit::Weeks => 604_800,
        }
    }

    fn word(self) -> &'static str {
        match self {
            Unit::Seconds => "seconds",
            Unit::Minutes => "minutes",
            Unit::Hours => "hours",
            Unit::Days => "days",
            Unit::Weeks => "weeks",
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Change {
    Scale { arith: Arith, by: Dec },
    Drop,
    Recode { from: String, to: String },
    Shift { by: i64, unit: Unit },
    Grow,
}

/// One statement. `share` is a fraction of the rows the conditions select, as a rational
/// `numerator / denominator`: 100% when the text gives none.
#[derive(Clone, Debug, PartialEq)]
pub struct Statement {
    pub text: String,
    pub change: Change,
    /// What the statement names: a column for a change of values, a table for the others.
    pub subject: String,
    pub share: (u128, u128),
    pub conditions: Vec<Condition>,
}

impl Statement {
    pub fn to_json(&self) -> Value {
        let (kind, detail) = match &self.change {
            Change::Scale { arith, by } => (
                "scale",
                json!({"op": match arith {Arith::Mul => "*=", Arith::Add => "+=", Arith::Sub => "-=", Arith::Set => "="}, "by": by.text()}),
            ),
            Change::Drop => ("drop", json!({})),
            Change::Recode { from, to } => ("recode", json!({"from": from, "to": to})),
            Change::Shift { by, unit } => ("shift", json!({"by": by, "unit": unit.word()})),
            Change::Grow => ("grow", json!({})),
        };
        json!({
            "kind": kind,
            "text": self.text,
            "subject": self.subject,
            "share": [self.share.0.to_string(), self.share.1.to_string()],
            "conditions": self.conditions.iter().map(condition_json).collect::<Vec<_>>(),
            "detail": detail,
        })
    }
}

fn literal_json(literal: &Literal) -> Value {
    match literal {
        Literal::Number(d) => json!({"number": d.text()}),
        Literal::Text(t) => json!({"text": t}),
        Literal::Bool(b) => json!({"bool": b}),
    }
}

fn condition_json(condition: &Condition) -> Value {
    let test = match &condition.test {
        Test::Compare(cmp, literal) => json!({
            "op": match cmp {Cmp::Eq => "=", Cmp::Ne => "!=", Cmp::Lt => "<", Cmp::Le => "<=", Cmp::Gt => ">", Cmp::Ge => ">="},
            "value": literal_json(literal),
        }),
        Test::In(values) => {
            json!({"op": "in", "values": values.iter().map(literal_json).collect::<Vec<_>>()})
        }
        Test::IsNull(null) => json!({"op": if *null {"is null"} else {"is not null"}}),
    };
    json!({"column": condition.column, "test": test})
}

#[derive(Clone, Debug, PartialEq)]
enum Token {
    Word(String),
    Number(Dec),
    Percent(Dec),
    Text(String),
    Symbol(&'static str),
}

fn describe(token: Option<&Token>) -> String {
    match token {
        None => "the end of the text".to_string(),
        Some(Token::Word(w)) => format!("'{w}'"),
        Some(Token::Number(d)) => format!("'{}'", d.text()),
        Some(Token::Percent(d)) => format!("'{}%'", d.text()),
        Some(Token::Text(t)) => format!("'{t}'"),
        Some(Token::Symbol(s)) => format!("'{s}'"),
    }
}

fn parse_number(text: &str) -> Result<Dec, String> {
    let (whole, fraction) = text.split_once('.').unwrap_or((text, ""));
    if whole.len() + fraction.len() > MAX_DIGITS {
        return Err(format!(
            "the number {text} has more than {MAX_DIGITS} digits"
        ));
    }
    let scale = u32::try_from(fraction.len()).map_err(|_| "a number is too long".to_string())?;
    if scale > MAX_DECIMALS {
        return Err(format!(
            "the number {text} has more than {MAX_DECIMALS} decimals"
        ));
    }
    let mantissa: i128 = format!("{whole}{fraction}")
        .parse()
        .map_err(|_| format!("{text} is not a number"))?;
    Ok(Dec { mantissa, scale })
}

fn tokenize(text: &str) -> Result<Vec<Token>, String> {
    if text.len() > MAX_TEXT {
        return Err(format!(
            "an intervention is at most {MAX_TEXT} bytes; this one has {}",
            text.len()
        ));
    }
    let chars: Vec<char> = text.chars().collect();
    let mut tokens = Vec::new();
    let mut at = 0;
    while at < chars.len() {
        let c = chars[at];
        let next = chars.get(at + 1).copied();
        if c.is_whitespace() {
            at += 1;
        } else if c == '\'' {
            let mut value = String::new();
            at += 1;
            loop {
                match chars.get(at) {
                    None => return Err("a string is not closed".to_string()),
                    Some('\'') if chars.get(at + 1) == Some(&'\'') => {
                        value.push('\'');
                        at += 2;
                    }
                    Some('\'') => {
                        at += 1;
                        break;
                    }
                    Some(&ch) if ch.is_control() => {
                        return Err("a string holds a control character".to_string());
                    }
                    Some(&ch) => {
                        value.push(ch);
                        at += 1;
                    }
                }
                if value.len() > MAX_WORD {
                    return Err(format!("a string is longer than {MAX_WORD} bytes"));
                }
            }
            tokens.push(Token::Text(value));
        } else if c.is_ascii_digit() || (c == '.' && next.is_some_and(|n| n.is_ascii_digit())) {
            let start = at;
            while at < chars.len() && (chars[at].is_ascii_digit() || chars[at] == '.') {
                at += 1;
            }
            let word: String = chars[start..at].iter().collect();
            if word.matches('.').count() > 1 || word.ends_with('.') {
                return Err(format!("{word} is not a number"));
            }
            let number = parse_number(&word)?;
            if chars.get(at) == Some(&'%') {
                at += 1;
                tokens.push(Token::Percent(number));
            } else {
                tokens.push(Token::Number(number));
            }
        } else if c.is_alphabetic() || c == '_' || c == '"' {
            let start = at;
            if c == '"' {
                at += 1;
                while at < chars.len() && chars[at] != '"' {
                    at += 1;
                }
                if at >= chars.len() {
                    return Err("a quoted name is not closed".to_string());
                }
                at += 1;
                let word: String = chars[start + 1..at - 1].iter().collect();
                if word.is_empty() || word.len() > MAX_WORD {
                    return Err("a quoted name is empty or too long".to_string());
                }
                tokens.push(Token::Word(word));
                continue;
            }
            while at < chars.len()
                && (chars[at].is_alphanumeric() || matches!(chars[at], '_' | '.' | '$'))
            {
                at += 1;
            }
            let word: String = chars[start..at].iter().collect();
            if word.len() > MAX_WORD {
                return Err(format!("a name is longer than {MAX_WORD} bytes"));
            }
            tokens.push(Token::Word(word));
        } else {
            let two: String = [c, next.unwrap_or(' ')].iter().collect();
            let symbol = match two.as_str() {
                "*=" => Some("*="),
                "+=" => Some("+="),
                "-=" => Some("-="),
                "->" => Some("->"),
                "!=" => Some("!="),
                "<>" => Some("<>"),
                "<=" => Some("<="),
                ">=" => Some(">="),
                _ => None,
            };
            if let Some(symbol) = symbol {
                tokens.push(Token::Symbol(symbol));
                at += 2;
                continue;
            }
            let symbol = match c {
                '=' => "=",
                '<' => "<",
                '>' => ">",
                ':' => ":",
                '(' => "(",
                ')' => ")",
                ',' => ",",
                ';' => ";",
                '+' => "+",
                '-' => "-",
                _ => {
                    return Err(format!(
                        "'{c}' is not part of the grammar of an intervention"
                    ));
                }
            };
            tokens.push(Token::Symbol(symbol));
            at += 1;
        }
    }
    Ok(tokens)
}

struct Reader<'a> {
    tokens: &'a [Token],
    at: usize,
}

impl Reader<'_> {
    fn peek(&self) -> Option<&Token> {
        self.tokens.get(self.at)
    }

    fn next(&mut self) -> Option<Token> {
        let token = self.tokens.get(self.at).cloned();
        self.at += 1;
        token
    }

    fn is_word(&self, word: &str) -> bool {
        matches!(self.peek(), Some(Token::Word(w)) if w.eq_ignore_ascii_case(word))
    }

    fn word(&mut self, word: &str) -> bool {
        let found = self.is_word(word);
        if found {
            self.at += 1;
        }
        found
    }

    fn expect_word(&mut self, word: &str) -> Result<(), String> {
        if self.word(word) {
            Ok(())
        } else {
            Err(format!(
                "expected '{word}', found {}",
                describe(self.peek())
            ))
        }
    }

    fn symbol(&mut self, symbol: &str) -> bool {
        let found = matches!(self.peek(), Some(Token::Symbol(s)) if *s == symbol);
        if found {
            self.at += 1;
        }
        found
    }

    fn expect_symbol(&mut self, symbol: &str) -> Result<(), String> {
        if self.symbol(symbol) {
            Ok(())
        } else {
            Err(format!(
                "expected '{symbol}', found {}",
                describe(self.peek())
            ))
        }
    }

    fn name(&mut self, what: &str) -> Result<String, String> {
        match self.next() {
            Some(Token::Word(w)) => Ok(w),
            other => Err(format!(
                "expected {what}, found {}",
                describe(other.as_ref())
            )),
        }
    }

    fn text(&mut self, what: &str) -> Result<String, String> {
        match self.next() {
            Some(Token::Text(t)) => Ok(t),
            other => Err(format!(
                "expected {what} in quotes, found {}",
                describe(other.as_ref())
            )),
        }
    }

    fn number(&mut self, what: &str) -> Result<Dec, String> {
        let negative = self.symbol("-");
        if !negative {
            self.symbol("+");
        }
        match self.next() {
            Some(Token::Number(d)) => Ok(if negative {
                Dec {
                    mantissa: -d.mantissa,
                    ..d
                }
            } else {
                d
            }),
            other => Err(format!(
                "expected {what}, found {}",
                describe(other.as_ref())
            )),
        }
    }

    /// A share written `30%`, as a fraction of at most `limit` percent when one is given.
    fn share(&mut self, limit: Option<u128>) -> Result<(u128, u128), String> {
        match self.next() {
            Some(Token::Percent(d)) => {
                let mantissa =
                    u128::try_from(d.mantissa).map_err(|_| "a share is not below 0".to_string())?;
                let denominator = 10u128
                    .checked_pow(d.scale)
                    .and_then(|p| p.checked_mul(100))
                    .ok_or("a share has too many decimals")?;
                if let Some(limit) = limit
                    && mantissa > limit * denominator / 100
                {
                    return Err(format!("a share of rows is at most {limit}%"));
                }
                if mantissa > 1_000_000 * denominator / 100 {
                    return Err("a share is at most 1000000%".to_string());
                }
                Ok((mantissa, denominator))
            }
            other => Err(format!(
                "expected a share such as 10%, found {}",
                describe(other.as_ref())
            )),
        }
    }

    fn literal(&mut self) -> Result<Literal, String> {
        match self.peek() {
            Some(Token::Text(_)) => Ok(Literal::Text(self.text("a value")?)),
            Some(Token::Word(w)) if w.eq_ignore_ascii_case("true") => {
                self.at += 1;
                Ok(Literal::Bool(true))
            }
            Some(Token::Word(w)) if w.eq_ignore_ascii_case("false") => {
                self.at += 1;
                Ok(Literal::Bool(false))
            }
            _ => Ok(Literal::Number(
                self.number("a number, a quoted text, true or false")?,
            )),
        }
    }

    fn conditions(&mut self) -> Result<Vec<Condition>, String> {
        let mut found = Vec::new();
        loop {
            if found.len() >= MAX_CONDITIONS {
                return Err(format!("a condition has at most {MAX_CONDITIONS} parts"));
            }
            let column = self.name("a column name")?;
            if column.contains('.') {
                return Err(format!(
                    "a condition names a column of the table alone, as in status = 'completed', not {column}"
                ));
            }
            let test = if self.word("in") {
                self.expect_symbol("(")?;
                let mut values = vec![self.literal()?];
                while self.symbol(",") {
                    if values.len() >= MAX_LIST {
                        return Err(format!("a list has at most {MAX_LIST} values"));
                    }
                    values.push(self.literal()?);
                }
                self.expect_symbol(")")?;
                Test::In(values)
            } else if self.word("is") {
                let negated = self.word("not");
                self.expect_word("null")?;
                Test::IsNull(!negated)
            } else {
                let cmp = match self.next() {
                    Some(Token::Symbol("=")) => Cmp::Eq,
                    Some(Token::Symbol("!=" | "<>")) => Cmp::Ne,
                    Some(Token::Symbol("<")) => Cmp::Lt,
                    Some(Token::Symbol("<=")) => Cmp::Le,
                    Some(Token::Symbol(">")) => Cmp::Gt,
                    Some(Token::Symbol(">=")) => Cmp::Ge,
                    other => {
                        return Err(format!(
                            "expected a comparison after {column}, found {}",
                            describe(other.as_ref())
                        ));
                    }
                };
                Test::Compare(cmp, self.literal()?)
            };
            found.push(Condition { column, test });
            if !self.word("and") {
                return Ok(found);
            }
        }
    }

    fn statement(&mut self) -> Result<Statement, String> {
        let start = self.at;
        let whole = (1, 1);
        let mut share = whole;
        let mut conditions = Vec::new();
        let (change, subject) = if self.word("drop") {
            share = self.share(Some(100))?;
            self.expect_word("of")?;
            (Change::Drop, self.name("a table")?)
        } else if self.word("add") {
            share = self.share(None)?;
            if !(self.word("rows") || self.word("row")) {
                return Err(format!("expected 'rows', found {}", describe(self.peek())));
            }
            self.expect_word("to")?;
            let table = self.name("a table")?;
            if self.word("like") || self.word("where") {
                conditions = self.conditions()?;
            }
            (Change::Grow, table)
        } else if self.word("shift") {
            let subject = self.name("a column")?;
            let sign = if self.symbol("-") {
                -1
            } else if self.symbol("+") {
                1
            } else {
                return Err(format!(
                    "expected + or - before the shift, as in +7 days, found {}",
                    describe(self.peek())
                ));
            };
            let n = match self.next() {
                Some(Token::Number(d)) if d.scale == 0 => {
                    i64::try_from(d.mantissa).map_err(|_| "a shift is too large".to_string())?
                }
                other => {
                    return Err(format!(
                        "expected a whole number to shift by, found {}",
                        describe(other.as_ref())
                    ));
                }
            };
            let unit = match self.next() {
                Some(Token::Word(w)) => match w.to_ascii_lowercase().as_str() {
                    "second" | "seconds" => Unit::Seconds,
                    "minute" | "minutes" => Unit::Minutes,
                    "hour" | "hours" => Unit::Hours,
                    "day" | "days" => Unit::Days,
                    "week" | "weeks" => Unit::Weeks,
                    _ => {
                        return Err(format!(
                            "'{w}' is not a unit; use seconds, minutes, hours, days or weeks"
                        ));
                    }
                },
                other => {
                    return Err(format!(
                        "expected a unit, found {}",
                        describe(other.as_ref())
                    ));
                }
            };
            let by = n
                .checked_mul(sign)
                .and_then(|n| n.checked_mul(unit.seconds()))
                .ok_or("a shift is too large")?;
            (Change::Shift { by, unit }, subject)
        } else {
            let subject = self.name("a column, or drop, add or shift")?;
            if self.symbol(":") {
                let from = self.text("the value to replace")?;
                self.expect_symbol("->")?;
                let to = self.text("the value to put")?;
                (Change::Recode { from, to }, subject)
            } else {
                let arith = match self.next() {
                    Some(Token::Symbol("*=")) => Arith::Mul,
                    Some(Token::Symbol("+=")) => Arith::Add,
                    Some(Token::Symbol("-=")) => Arith::Sub,
                    Some(Token::Symbol("=")) => Arith::Set,
                    other => {
                        return Err(format!(
                            "expected *=, +=, -=, = or ':' after {subject}, found {}",
                            describe(other.as_ref())
                        ));
                    }
                };
                let by = self.number("a number")?;
                (Change::Scale { arith, by }, subject)
            }
        };
        if matches!(
            change,
            Change::Scale { .. } | Change::Recode { .. } | Change::Shift { .. }
        ) && self.word("for")
        {
            share = self.share(Some(100))?;
        }
        if matches!(
            change,
            Change::Drop | Change::Scale { .. } | Change::Recode { .. } | Change::Shift { .. }
        ) && self.word("where")
        {
            conditions = self.conditions()?;
        }
        if !matches!(self.peek(), None | Some(Token::Symbol(";"))) {
            return Err(format!(
                "unexpected {} after the statement",
                describe(self.peek())
            ));
        }
        let text = render(&self.tokens[start..self.at]);
        Ok(Statement {
            text,
            change,
            subject,
            share,
            conditions,
        })
    }
}

fn render(tokens: &[Token]) -> String {
    tokens
        .iter()
        .map(|t| match t {
            Token::Word(w) => w.clone(),
            Token::Number(d) => d.text(),
            Token::Percent(d) => format!("{}%", d.text()),
            Token::Text(t) => format!("'{}'", t.replace('\'', "''")),
            Token::Symbol(s) => (*s).to_string(),
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// Read an intervention: its statements, or the first thing that is not the grammar.
pub fn parse(text: &str) -> Result<Vec<Statement>, String> {
    let tokens = tokenize(text)?;
    let mut reader = Reader {
        tokens: &tokens,
        at: 0,
    };
    let mut statements = Vec::new();
    while reader.peek().is_some() {
        if reader.symbol(";") {
            continue;
        }
        if statements.len() >= MAX_STATEMENTS {
            return Err(format!(
                "an intervention has at most {MAX_STATEMENTS} statements"
            ));
        }
        let number = statements.len() + 1;
        statements.push(
            reader
                .statement()
                .map_err(|e| format!("statement {number}: {e}"))?,
        );
    }
    if statements.is_empty() {
        return Err("the intervention is empty".to_string());
    }
    Ok(statements)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_price_rise_on_the_completed_orders() {
        let s = parse("raw.orders.amount *= 1.05 where status = 'completed'").unwrap();
        assert_eq!(s.len(), 1);
        assert_eq!(s[0].subject, "raw.orders.amount");
        assert_eq!(
            s[0].change,
            Change::Scale {
                arith: Arith::Mul,
                by: Dec {
                    mantissa: 105,
                    scale: 2
                }
            }
        );
        assert_eq!(s[0].conditions.len(), 1);
        assert_eq!(s[0].share, (1, 1));
    }

    #[test]
    fn churn_a_mix_shift_a_delay_and_growth() {
        let s = parse(
            "drop 10% of raw.customers where segment = 'smb'; \
             raw.payments.payment_method: 'coupon' -> 'credit_card' for 30%; \
             shift raw.orders.order_date +7 days; \
             add 20% rows to raw.orders like status = 'completed'",
        )
        .unwrap();
        assert_eq!(s.len(), 4);
        assert_eq!(s[0].change, Change::Drop);
        assert_eq!(s[0].share, (10, 100));
        assert_eq!(
            s[1].change,
            Change::Recode {
                from: "coupon".into(),
                to: "credit_card".into()
            }
        );
        assert_eq!(s[1].share, (30, 100));
        assert_eq!(
            s[2].change,
            Change::Shift {
                by: 7 * 86_400,
                unit: Unit::Days
            }
        );
        assert_eq!(s[3].change, Change::Grow);
        assert_eq!(s[3].subject, "raw.orders");
        assert_eq!(s[3].conditions.len(), 1);
    }

    #[test]
    fn conditions_join_with_and_and_read_lists_and_nulls() {
        let s = parse(
            "raw.t.x -= 2 where a in ('p', 'q') and b >= -3.5 and c is not null and d = true",
        )
        .unwrap();
        assert_eq!(s[0].conditions.len(), 4);
        assert_eq!(s[0].conditions[2].test, Test::IsNull(false));
    }

    #[test]
    fn a_decimal_share_is_exact() {
        let s = parse("drop 12.5% of t").unwrap();
        assert_eq!(s[0].share, (125, 1000));
    }

    #[test]
    fn what_is_not_the_grammar_is_an_error_that_says_where() {
        for text in [
            "",
            ";",
            "raw.orders.amount",
            "raw.orders.amount *= ",
            "raw.orders.amount *= 1.05 where",
            "raw.orders.amount *= 1.05 where status ~ 'x'",
            "drop 110% of raw.customers",
            "drop of raw.customers",
            "shift raw.orders.d 7 days",
            "shift raw.orders.d +7 fortnights",
            "shift raw.orders.d +1.5 days",
            "add 20% rows raw.orders",
            "raw.t.c: 'a' -> b",
            "raw.t.c: 'a' -> 'b' trailing",
            "raw.t.x *= 1 where a.b = 1",
            "raw.t.x *= 1.0000000000000000001",
            "raw.t.x *= 'abc",
            "raw.t.x *= 1 @",
        ] {
            assert!(parse(text).is_err(), "{text:?} was accepted");
        }
        let error = parse("drop 10% of raw.customers where").unwrap_err();
        assert!(error.starts_with("statement 1:"), "{error}");
    }

    #[test]
    fn the_text_and_its_parts_are_bounded() {
        assert!(
            parse(&format!(
                "raw.t.x *= 1 where a = '{}'",
                "z".repeat(MAX_TEXT)
            ))
            .is_err()
        );
        let many = vec!["drop 1% of t"; MAX_STATEMENTS + 1].join(";");
        assert!(parse(&many).unwrap_err().contains("statements"));
        let wide = vec!["a = 1"; MAX_CONDITIONS + 1].join(" and ");
        assert!(parse(&format!("t.x *= 2 where {wide}")).is_err());
        let long = format!("t.x *= 2 where a = '{}'", "z".repeat(MAX_WORD + 1));
        assert!(parse(&long).is_err());
        let list = (0..=MAX_LIST)
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join(",");
        assert!(parse(&format!("t.x *= 2 where a in ({list})")).is_err());
        assert!(parse(&"(".repeat(100_000)).is_err());
    }

    #[test]
    fn a_quoted_string_keeps_its_quote() {
        let s = parse("t.c: 'it''s' -> 'x'").unwrap();
        assert_eq!(
            s[0].change,
            Change::Recode {
                from: "it's".into(),
                to: "x".into()
            }
        );
        assert!(s[0].text.contains("'it''s'"));
    }
}

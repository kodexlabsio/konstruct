//! The parser of the expression languages of Alteryx and Informatica.

/// The language an expression is written in.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Lang {
    Alteryx,
    Informatica,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Op {
    Add,
    Sub,
    Mul,
    Div,
    Rem,
    Concat,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
    And,
    Or,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Kind {
    Num(String),
    Str(String),
    Bool(bool),
    Null,
    Field(String),
    /// A field of another row: Alteryx's `[Row-1:name]`, with the offset.
    Row(i32, String),
    /// A parameter or variable: `$$Name`, `$Name`.
    Param(String),
    Neg(Box<Expr>),
    Not(Box<Expr>),
    Bin(Op, Box<Expr>, Box<Expr>),
    Call(String, Vec<Expr>),
    /// `:LKP.name(arguments)`.
    Lookup(String, Vec<Expr>),
    If(Vec<(Expr, Expr)>, Option<Box<Expr>>),
    In(Box<Expr>, Vec<Expr>, bool),
}

#[derive(Clone, Debug, PartialEq)]
pub struct Expr {
    pub kind: Kind,
    pub depth: u32,
}

/// The deepest an expression may nest.
pub const MAX_DEPTH: u32 = 400;
/// The most tokens an expression may have.
pub const MAX_TOKENS: usize = 20_000;

#[derive(Clone, Debug, PartialEq)]
enum Tok {
    Num(String),
    Str(String),
    /// `[name]`, or a name in double quotes where the language writes names that way.
    Field(String),
    Word(String),
    Sym(&'static str),
    Open,
    Close,
    Comma,
}

const SYMBOLS: [&str; 22] = [
    "||", "&&", "==", "!=", "<>", "<=", ">=", "^=", "+", "-", "*", "/", "%", "=", "<", ">", "!",
    "^", "&", "|", "~", "?",
];

fn lex(text: &str, lang: Lang) -> Result<Vec<Tok>, String> {
    let chars: Vec<char> = text.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        if out.len() > MAX_TOKENS {
            return Err("the expression is too long".into());
        }
        if c.is_whitespace() {
            i += 1;
        } else if c == '/' && chars.get(i + 1) == Some(&'/')
            || (lang == Lang::Informatica && c == '-' && chars.get(i + 1) == Some(&'-'))
        {
            while i < chars.len() && chars[i] != '\n' {
                i += 1;
            }
        } else if c == '/' && chars.get(i + 1) == Some(&'*') {
            i += 2;
            while i < chars.len() && !(chars[i] == '*' && chars.get(i + 1) == Some(&'/')) {
                i += 1;
            }
            i += 2;
        } else if c == '(' {
            out.push(Tok::Open);
            i += 1;
        } else if c == ')' {
            out.push(Tok::Close);
            i += 1;
        } else if c == ',' {
            out.push(Tok::Comma);
            i += 1;
        } else if c == '[' && lang == Lang::Alteryx {
            let end = chars[i + 1..]
                .iter()
                .position(|&x| x == ']')
                .ok_or("an unclosed [")?;
            out.push(Tok::Field(chars[i + 1..i + 1 + end].iter().collect()));
            i += end + 2;
        } else if c == '"' && lang == Lang::Informatica {
            let end = chars[i + 1..]
                .iter()
                .position(|&x| x == '"')
                .ok_or("an unclosed quoted name")?;
            out.push(Tok::Field(chars[i + 1..i + 1 + end].iter().collect()));
            i += end + 2;
        } else if c == '\'' || c == '"' {
            let mut value = String::new();
            i += 1;
            loop {
                match chars.get(i) {
                    None => return Err("an unclosed string".into()),
                    Some('\\') if lang == Lang::Alteryx && chars.get(i + 1) == Some(&c) => {
                        value.push(c);
                        i += 2;
                    }
                    Some(&x) if x == c => {
                        if chars.get(i + 1) == Some(&c) {
                            value.push(c);
                            i += 2;
                        } else {
                            i += 1;
                            break;
                        }
                    }
                    Some(&x) => {
                        value.push(x);
                        i += 1;
                    }
                }
            }
            out.push(Tok::Str(value));
        } else if c.is_ascii_digit()
            || (c == '.' && chars.get(i + 1).is_some_and(char::is_ascii_digit))
        {
            let start = i;
            while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
                i += 1;
            }
            if i < chars.len()
                && matches!(chars[i], 'e' | 'E')
                && chars
                    .get(i + 1)
                    .is_some_and(|x| x.is_ascii_digit() || matches!(x, '+' | '-'))
            {
                i += 2;
                while i < chars.len() && chars[i].is_ascii_digit() {
                    i += 1;
                }
            }
            out.push(Tok::Num(chars[start..i].iter().collect()));
        } else if c.is_alphabetic()
            || matches!(c, '_' | '$' | '#' | '@')
            || (c == ':' && chars.get(i + 1).is_some_and(|x| x.is_alphabetic()))
        {
            let start = i;
            let dotted = c == ':' || c == '$';
            i += 1;
            while i < chars.len()
                && (chars[i].is_alphanumeric()
                    || matches!(chars[i], '_' | '$' | '#' | '@')
                    || (dotted && chars[i] == '.'))
            {
                i += 1;
            }
            out.push(Tok::Word(chars[start..i].iter().collect()));
        } else {
            let two: String = chars[i..chars.len().min(i + 2)].iter().collect();
            let found = SYMBOLS
                .iter()
                .find(|s| two.starts_with(**s))
                .ok_or_else(|| format!("an unexpected {c:?}"))?;
            out.push(Tok::Sym(found));
            i += found.len();
        }
    }
    Ok(out)
}

struct Parser {
    tokens: Vec<Tok>,
    at: usize,
    lang: Lang,
    /// How deep the descent is now: counted on the way down, so a text nested past
    /// [`MAX_DEPTH`] is refused before it is recursed into, on any stack.
    nest: u32,
}

/// One more than the deepest of `children`, or a refusal past [`MAX_DEPTH`].
fn depth_over<'a>(children: impl IntoIterator<Item = &'a Expr>) -> Result<u32, String> {
    let depth = 1 + children.into_iter().map(|c| c.depth).max().unwrap_or(0);
    if depth > MAX_DEPTH {
        return Err("the expression nests too deeply".into());
    }
    Ok(depth)
}

fn bin(op: Op, left: Expr, right: Expr) -> Result<Expr, String> {
    let depth = depth_over([&left, &right])?;
    Ok(Expr {
        kind: Kind::Bin(op, Box::new(left), Box::new(right)),
        depth,
    })
}

fn leaf(kind: Kind) -> Expr {
    Expr { kind, depth: 1 }
}

impl Parser {
    /// Descends one level through `step`, or refuses past [`MAX_DEPTH`] without descending.
    fn descend<T>(
        &mut self,
        step: impl FnOnce(&mut Self) -> Result<T, String>,
    ) -> Result<T, String> {
        if self.nest >= MAX_DEPTH {
            return Err(format!("the expression nests more than {MAX_DEPTH} levels"));
        }
        self.nest += 1;
        let result = step(self);
        self.nest -= 1;
        result
    }

    fn peek(&self) -> Option<&Tok> {
        self.tokens.get(self.at)
    }

    fn word(&self, name: &str) -> bool {
        matches!(self.peek(), Some(Tok::Word(w)) if w.eq_ignore_ascii_case(name))
    }

    fn sym(&self, name: &str) -> bool {
        matches!(self.peek(), Some(Tok::Sym(s)) if *s == name)
    }

    fn expect(&mut self, tok: &Tok) -> Result<(), String> {
        if self.peek() == Some(tok) {
            self.at += 1;
            Ok(())
        } else {
            Err(format!("expected {tok:?}"))
        }
    }

    fn expect_word(&mut self, name: &str) -> Result<(), String> {
        if self.word(name) {
            self.at += 1;
            Ok(())
        } else {
            Err(format!("expected {name}"))
        }
    }

    fn or(&mut self) -> Result<Expr, String> {
        self.descend(|this| this.or_inner())
    }

    fn or_inner(&mut self) -> Result<Expr, String> {
        crate::stack::deeper(|| {
            let mut left = self.and()?;
            loop {
                let is_or = self.word("or") || (self.lang == Lang::Alteryx && self.sym("||"));
                if !is_or {
                    return Ok(left);
                }
                self.at += 1;
                let right = self.and()?;
                left = bin(Op::Or, left, right)?;
            }
        })
    }

    fn and(&mut self) -> Result<Expr, String> {
        let mut left = self.not()?;
        while self.word("and") || self.sym("&&") {
            self.at += 1;
            let right = self.not()?;
            left = bin(Op::And, left, right)?;
        }
        Ok(left)
    }

    fn not(&mut self) -> Result<Expr, String> {
        if self.word("not")
            && !matches!(self.tokens.get(self.at + 1), Some(Tok::Word(w)) if w.eq_ignore_ascii_case("in"))
            || self.sym("!")
        {
            self.at += 1;
            let inner = self.descend(Self::not)?;
            let depth = depth_over([&inner])?;
            return Ok(Expr {
                kind: Kind::Not(Box::new(inner)),
                depth,
            });
        }
        self.comparison()
    }

    fn comparison(&mut self) -> Result<Expr, String> {
        let mut left = self.additive()?;
        loop {
            if self.word("in")
                || (self.word("not")
                    && matches!(self.tokens.get(self.at + 1), Some(Tok::Word(w)) if w.eq_ignore_ascii_case("in")))
            {
                let negated = self.word("not");
                self.at += if negated { 2 } else { 1 };
                self.expect(&Tok::Open)?;
                let items = self.arguments()?;
                let depth = depth_over(items.iter().chain([&left]))?;
                left = Expr {
                    kind: Kind::In(Box::new(left), items, negated),
                    depth,
                };
                continue;
            }
            let op = match self.peek() {
                Some(Tok::Sym("=" | "==")) => Op::Eq,
                Some(Tok::Sym("!=" | "<>" | "^=")) => Op::Ne,
                Some(Tok::Sym("<")) => Op::Lt,
                Some(Tok::Sym("<=")) => Op::Le,
                Some(Tok::Sym(">")) => Op::Gt,
                Some(Tok::Sym(">=")) => Op::Ge,
                _ => return Ok(left),
            };
            self.at += 1;
            let right = self.additive()?;
            left = bin(op, left, right)?;
        }
    }

    fn additive(&mut self) -> Result<Expr, String> {
        let mut left = self.multiplicative()?;
        let (mut joins, mut sums) = (false, false);
        loop {
            let op = match self.peek() {
                Some(Tok::Sym("+")) => Op::Add,
                Some(Tok::Sym("-")) => Op::Sub,
                Some(Tok::Sym("||")) if self.lang == Lang::Informatica => Op::Concat,
                _ => return Ok(left),
            };
            if op == Op::Concat {
                joins = true;
            } else {
                sums = true;
            }
            // How `||` ranks against `+` and `-` is read one way here and another there, so a
            // chain that mixes them without parentheses is not read.
            if joins && sums {
                return Err("`||` is mixed with `+` or `-` without parentheses".into());
            }
            self.at += 1;
            let right = self.multiplicative()?;
            left = bin(op, left, right)?;
        }
    }

    fn multiplicative(&mut self) -> Result<Expr, String> {
        let mut left = self.unary()?;
        loop {
            let op = match self.peek() {
                Some(Tok::Sym("*")) => Op::Mul,
                Some(Tok::Sym("/")) => Op::Div,
                Some(Tok::Sym("%")) => Op::Rem,
                _ => return Ok(left),
            };
            self.at += 1;
            let right = self.unary()?;
            left = bin(op, left, right)?;
        }
    }

    fn unary(&mut self) -> Result<Expr, String> {
        if self.sym("-") {
            self.at += 1;
            let inner = self.descend(Self::unary)?;
            let depth = depth_over([&inner])?;
            return Ok(Expr {
                kind: Kind::Neg(Box::new(inner)),
                depth,
            });
        }
        if self.sym("+") {
            self.at += 1;
            return self.descend(Self::unary);
        }
        self.primary()
    }

    /// Arguments up to the closing parenthesis, which it consumes; the opening is consumed.
    fn arguments(&mut self) -> Result<Vec<Expr>, String> {
        let mut items = Vec::new();
        if self.peek() == Some(&Tok::Close) {
            self.at += 1;
            return Ok(items);
        }
        loop {
            items.push(self.or()?);
            match self.peek() {
                Some(Tok::Comma) => self.at += 1,
                Some(Tok::Close) => {
                    self.at += 1;
                    return Ok(items);
                }
                _ => return Err("expected , or )".into()),
            }
        }
    }

    fn primary(&mut self) -> Result<Expr, String> {
        crate::stack::deeper(|| self.primary_inner())
    }

    fn primary_inner(&mut self) -> Result<Expr, String> {
        let Some(token) = self.tokens.get(self.at).cloned() else {
            return Err("the expression ends early".into());
        };
        self.at += 1;
        match token {
            Tok::Num(n) => Ok(leaf(Kind::Num(n))),
            Tok::Str(s) => Ok(leaf(Kind::Str(s))),
            Tok::Field(name) => Ok(leaf(row_or_field(&name))),
            Tok::Open => {
                let inner = self.or()?;
                self.expect(&Tok::Close)?;
                Ok(inner)
            }
            Tok::Word(word) => self.word_primary(word),
            // `COUNT(*)`: the star is the rows, which a call reads as a name.
            Tok::Sym("*") => Ok(leaf(Kind::Field("*".into()))),
            other => Err(format!("unexpected {other:?}")),
        }
    }

    fn word_primary(&mut self, word: String) -> Result<Expr, String> {
        let lower = word.to_ascii_lowercase();
        if lower == "if" && self.lang == Lang::Alteryx {
            return self.if_block();
        }
        if self.peek() == Some(&Tok::Open) {
            self.at += 1;
            let args = self.arguments()?;
            let depth = depth_over(&args)?;
            if let Some(name) = word
                .strip_prefix(":LKP.")
                .or_else(|| word.strip_prefix(":lkp."))
            {
                return Ok(Expr {
                    kind: Kind::Lookup(name.to_string(), args),
                    depth,
                });
            }
            return Ok(Expr {
                kind: Kind::Call(word, args),
                depth,
            });
        }
        match lower.as_str() {
            "true" => Ok(leaf(Kind::Bool(true))),
            "false" => Ok(leaf(Kind::Bool(false))),
            "null" => Ok(leaf(Kind::Null)),
            _ if word.starts_with('$') => Ok(leaf(Kind::Param(word))),
            _ if self.lang == Lang::Informatica => Ok(leaf(Kind::Field(word))),
            _ => Err(format!("unexpected {word}")),
        }
    }

    fn if_block(&mut self) -> Result<Expr, String> {
        let mut branches = Vec::new();
        let mut otherwise = None;
        loop {
            let condition = self.or()?;
            self.expect_word("then")?;
            let value = self.or()?;
            branches.push((condition, value));
            if self.word("elseif") {
                self.at += 1;
            } else if self.word("else") {
                self.at += 1;
                otherwise = Some(Box::new(self.or()?));
                self.expect_word("endif")?;
                break;
            } else {
                self.expect_word("endif")?;
                break;
            }
        }
        let depth = depth_over(
            branches
                .iter()
                .flat_map(|(c, v)| [c, v])
                .chain(otherwise.as_deref()),
        )?;
        Ok(Expr {
            kind: Kind::If(branches, otherwise),
            depth,
        })
    }
}

/// `[Row-1:name]` is a field of the row before; any other bracketed text is a field's name.
fn row_or_field(name: &str) -> Kind {
    let lower = name.to_ascii_lowercase();
    if let Some(rest) = lower.strip_prefix("row") {
        let sign = rest.chars().next();
        if matches!(sign, Some('+' | '-'))
            && let Some(colon) = rest.find(':')
            && let Ok(offset) = rest[..colon].parse::<i32>()
        {
            // The field's own spelling, after the first colon of the original.
            let at = name.find(':').map_or(0, |c| c + 1);
            return Kind::Row(offset, name[at..].trim().to_string());
        }
    }
    Kind::Field(name.to_string())
}

/// `text` as an expression of `lang`.
pub fn parse(text: &str, lang: Lang) -> Result<Expr, String> {
    let tokens = lex(text, lang)?;
    if tokens.is_empty() {
        return Err("the expression is empty".into());
    }
    let mut parser = Parser {
        tokens,
        at: 0,
        lang,
        nest: 0,
    };
    let expr = parser.or()?;
    if parser.at < parser.tokens.len() {
        return Err(format!("unexpected {:?}", parser.tokens[parser.at]));
    }
    Ok(expr)
}

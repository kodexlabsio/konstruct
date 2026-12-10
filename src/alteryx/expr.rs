//! The Alteryx expression language as SQL.

use crate::flowsql::expr::{Expr, Kind, Lang, Op, parse};
use crate::flowsql::sql::{self, Quote};

/// What an expression's value is, where it is known: `+` joins strings and adds numbers.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Ty {
    Str,
    Num,
    Bool,
    Unknown,
}

/// What an expression needs from the tool it is in.
pub struct Cx<'a> {
    pub quote: Quote,
    /// The SQL and type of an input field, or None where the name is not among the fields.
    pub field: &'a dyn Fn(&str) -> Option<(String, Ty)>,
    /// A field of another row (`[Row-1:x]`), as the SQL of the window function that reads it.
    pub row: &'a dyn Fn(i32, &str) -> String,
    /// Set when the expression reads another row.
    pub row_dependent: bool,
}

/// The SQL of `text` and the type of its value.
///
/// # Errors
///
/// The text is not an Alteryx expression.
pub fn translate(text: &str, cx: &mut Cx) -> Result<(String, Ty), String> {
    let tree = parse(text, Lang::Alteryx)?;
    emit(&tree, cx)
}

fn emit(e: &Expr, cx: &mut Cx) -> Result<(String, Ty), String> {
    crate::stack::deeper(|| emit_inner(e, cx))
}

fn operands(items: &[Expr], cx: &mut Cx) -> Result<Vec<(String, Ty)>, String> {
    items.iter().map(|item| emit(item, cx)).collect()
}

fn emit_inner(e: &Expr, cx: &mut Cx) -> Result<(String, Ty), String> {
    Ok(match &e.kind {
        Kind::Num(n) => (n.clone(), Ty::Num),
        Kind::Str(s) => (sql::string(s), Ty::Str),
        Kind::Bool(b) => ((if *b { "TRUE" } else { "FALSE" }).into(), Ty::Bool),
        Kind::Null => ("NULL".into(), Ty::Unknown),
        Kind::Field(name) => {
            (cx.field)(name).unwrap_or_else(|| (sql::ident(name, cx.quote), Ty::Unknown))
        }
        Kind::Row(offset, name) => {
            cx.row_dependent = true;
            ((cx.row)(*offset, name), Ty::Unknown)
        }
        Kind::Param(name) => return Err(format!("{name} is not a field")),
        Kind::Lookup(name, _) => return Err(format!("{name} is not an Alteryx function")),
        Kind::Neg(inner) => (format!("(-{})", emit(inner, cx)?.0), Ty::Num),
        Kind::Not(inner) => (format!("(NOT {})", emit(inner, cx)?.0), Ty::Bool),
        Kind::Bin(op, left, right) => {
            let (l, lt) = emit(left, cx)?;
            let (r, rt) = emit(right, cx)?;
            match op {
                Op::Add if lt == Ty::Str || rt == Ty::Str => (format!("({l} || {r})"), Ty::Str),
                Op::Concat => (format!("({l} || {r})"), Ty::Str),
                Op::Add => (format!("({l} + {r})"), Ty::Num),
                Op::Sub => (format!("({l} - {r})"), Ty::Num),
                Op::Mul => (format!("({l} * {r})"), Ty::Num),
                Op::Div => (format!("({l} / {r})"), Ty::Num),
                Op::Rem => (format!("({l} % {r})"), Ty::Num),
                Op::Eq => (format!("({l} = {r})"), Ty::Bool),
                Op::Ne => (format!("({l} <> {r})"), Ty::Bool),
                Op::Lt => (format!("({l} < {r})"), Ty::Bool),
                Op::Le => (format!("({l} <= {r})"), Ty::Bool),
                Op::Gt => (format!("({l} > {r})"), Ty::Bool),
                Op::Ge => (format!("({l} >= {r})"), Ty::Bool),
                Op::And => (format!("({l} AND {r})"), Ty::Bool),
                Op::Or => (format!("({l} OR {r})"), Ty::Bool),
            }
        }
        Kind::In(value, items, negated) => {
            let (v, _) = emit(value, cx)?;
            let list = operands(items, cx)?
                .into_iter()
                .map(|(s, _)| s)
                .collect::<Vec<_>>()
                .join(", ");
            let word = if *negated { "NOT IN" } else { "IN" };
            (format!("({v} {word} ({list}))"), Ty::Bool)
        }
        Kind::If(branches, otherwise) => {
            let mut out = String::from("CASE");
            let mut ty = Ty::Unknown;
            for (condition, value) in branches {
                let (c, _) = emit(condition, cx)?;
                let (v, vt) = emit(value, cx)?;
                if ty == Ty::Unknown {
                    ty = vt;
                }
                out.push_str(&format!(" WHEN {c} THEN {v}"));
            }
            if let Some(other) = otherwise {
                out.push_str(&format!(" ELSE {}", emit(other, cx)?.0));
            }
            out.push_str(" END");
            (out, ty)
        }
        Kind::Call(name, args) => call(name, args, cx)?,
    })
}

/// The exact text of a string literal argument.
fn literal(e: &Expr) -> Option<&str> {
    match &e.kind {
        Kind::Str(s) => Some(s),
        _ => None,
    }
}

fn integer(e: &Expr) -> Option<i64> {
    match &e.kind {
        Kind::Num(n) => n.parse().ok(),
        _ => None,
    }
}

/// The unit of a date function as a singular lower-case word.
fn unit(e: &Expr) -> Option<String> {
    let text = literal(e)?.trim().to_ascii_lowercase();
    let singular = text.strip_suffix('s').unwrap_or(&text);
    (!singular.is_empty() && singular.chars().all(|c| c.is_ascii_alphabetic()))
        .then(|| singular.to_string())
}

fn call(name: &str, args: &[Expr], cx: &mut Cx) -> Result<(String, Ty), String> {
    let lower = name.to_ascii_lowercase();
    let n = args.len();
    let sqls = |cx: &mut Cx| -> Result<Vec<String>, String> {
        Ok(operands(args, cx)?.into_iter().map(|(s, _)| s).collect())
    };
    let plain = |function: &str, ty: Ty, cx: &mut Cx| -> Result<(String, Ty), String> {
        Ok((format!("{function}({})", sqls(cx)?.join(", ")), ty))
    };
    let known = match (lower.as_str(), n) {
        ("iif", 3) => {
            let a = sqls(cx)?;
            Some((
                format!("CASE WHEN {} THEN {} ELSE {} END", a[0], a[1], a[2]),
                Ty::Unknown,
            ))
        }
        ("switch", 2..) if n.is_multiple_of(2) => {
            let a = sqls(cx)?;
            let mut out = format!("CASE {}", a[0]);
            for pair in a[2..].chunks(2) {
                out.push_str(&format!(" WHEN {} THEN {}", pair[0], pair[1]));
            }
            out.push_str(&format!(" ELSE {} END", a[1]));
            Some((out, Ty::Unknown))
        }
        ("null", 0) => Some(("NULL".into(), Ty::Unknown)),
        ("isnull", 1) => Some((format!("({} IS NULL)", sqls(cx)?[0]), Ty::Bool)),
        ("isempty", 1) => {
            let a = sqls(cx)?;
            Some((format!("({0} IS NULL OR {0} = '')", a[0]), Ty::Bool))
        }
        ("contains" | "startswith" | "endswith", 2) => {
            let a = sqls(cx)?;
            // `%` and `_` in the text searched for are themselves, and all three ignore case, as Alteryx's do.
            let escape = |text: &str| {
                text.replace('\\', "\\\\")
                    .replace('%', "\\%")
                    .replace('_', "\\_")
            };
            let sql = match (lower.as_str(), literal(&args[1])) {
                ("contains", Some(text)) => format!(
                    "(LOWER({}) LIKE {} ESCAPE '\\')",
                    a[0],
                    sql::string(&format!("%{}%", escape(&text.to_lowercase())))
                ),
                ("startswith", Some(text)) => format!(
                    "(LOWER({}) LIKE {} ESCAPE '\\')",
                    a[0],
                    sql::string(&format!("{}%", escape(&text.to_lowercase())))
                ),
                ("endswith", Some(text)) => format!(
                    "(LOWER({}) LIKE {} ESCAPE '\\')",
                    a[0],
                    sql::string(&format!("%{}", escape(&text.to_lowercase())))
                ),
                ("contains", None) => {
                    format!("(POSITION(LOWER({}) IN LOWER({})) > 0)", a[1], a[0])
                }
                ("startswith", None) => {
                    format!("(LOWER(LEFT({0}, LENGTH({1}))) = LOWER({1}))", a[0], a[1])
                }
                _ => format!("(LOWER(RIGHT({0}, LENGTH({1}))) = LOWER({1}))", a[0], a[1]),
            };
            Some((sql, Ty::Bool))
        }
        ("length", 1) => Some(plain("LENGTH", Ty::Num, cx)?),
        ("left", 2) => Some(plain("LEFT", Ty::Str, cx)?),
        ("right", 2) => Some(plain("RIGHT", Ty::Str, cx)?),
        ("substring", 2 | 3) => {
            let a = sqls(cx)?;
            let start = match integer(&args[1]) {
                Some(value) => (value + 1).to_string(),
                None => format!("({} + 1)", a[1]),
            };
            let mut parts = vec![a[0].clone(), start];
            parts.extend(a.get(2).cloned());
            Some((format!("SUBSTRING({})", parts.join(", ")), Ty::Str))
        }
        ("trim", 1 | 2) => Some(plain("TRIM", Ty::Str, cx)?),
        ("trimleft", 1 | 2) => Some(plain("LTRIM", Ty::Str, cx)?),
        ("trimright", 1 | 2) => Some(plain("RTRIM", Ty::Str, cx)?),
        ("uppercase", 1) => Some(plain("UPPER", Ty::Str, cx)?),
        ("lowercase", 1) => Some(plain("LOWER", Ty::Str, cx)?),
        ("titlecase", 1) => Some(plain("INITCAP", Ty::Str, cx)?),
        ("replace", 3) => Some(plain("REPLACE", Ty::Str, cx)?),
        ("padleft", 3) => Some(plain("LPAD", Ty::Str, cx)?),
        ("padright", 3) => Some(plain("RPAD", Ty::Str, cx)?),
        ("reverse", 1) => Some(plain("REVERSE", Ty::Str, cx)?),
        ("findstring", 2) => {
            let a = sqls(cx)?;
            Some((format!("(POSITION({} IN {}) - 1)", a[1], a[0]), Ty::Num))
        }
        ("regex_replace", 3) => Some(plain("REGEXP_REPLACE", Ty::Str, cx)?),
        ("regex_match", 2) => Some(plain("REGEXP_LIKE", Ty::Bool, cx)?),
        ("tonumber", 1) => Some((format!("CAST({} AS DOUBLE)", sqls(cx)?[0]), Ty::Num)),
        ("tostring", 1) => Some((format!("CAST({} AS VARCHAR)", sqls(cx)?[0]), Ty::Str)),
        ("tostring", 2) => {
            let a = sqls(cx)?;
            Some((
                format!("CAST(ROUND({}, {}) AS VARCHAR)", a[0], a[1]),
                Ty::Str,
            ))
        }
        ("abs", 1) => Some(plain("ABS", Ty::Num, cx)?),
        ("ceil", 1) => Some(plain("CEIL", Ty::Num, cx)?),
        ("floor", 1) => Some(plain("FLOOR", Ty::Num, cx)?),
        ("sqrt", 1) => Some(plain("SQRT", Ty::Num, cx)?),
        ("exp", 1) => Some(plain("EXP", Ty::Num, cx)?),
        ("log", 1) => Some(plain("LN", Ty::Num, cx)?),
        ("log10", 1) => Some(plain("LOG10", Ty::Num, cx)?),
        ("pow", 2) => Some(plain("POWER", Ty::Num, cx)?),
        ("mod", 2) => Some(plain("MOD", Ty::Num, cx)?),
        ("min", 2..) => Some(plain("LEAST", Ty::Num, cx)?),
        ("max", 2..) => Some(plain("GREATEST", Ty::Num, cx)?),
        ("sign" | "sin" | "cos" | "tan" | "asin" | "acos" | "atan", 1) => {
            Some(plain(&lower.to_ascii_uppercase(), Ty::Num, cx)?)
        }
        ("atan2", 2) => Some(plain("ATAN2", Ty::Num, cx)?),
        ("pi", 0) => Some(("PI()".into(), Ty::Num)),
        ("round", 1) => Some(plain("ROUND", Ty::Num, cx)?),
        ("round", 2) => {
            let a = sqls(cx)?;
            let digits = match &args[1].kind {
                Kind::Num(text) => match text.as_str() {
                    "1" => Some(0),
                    "10" => Some(-1),
                    "100" => Some(-2),
                    "0.1" => Some(1),
                    "0.01" => Some(2),
                    "0.001" => Some(3),
                    _ => None,
                },
                _ => None,
            };
            Some(match digits {
                Some(d) => (format!("ROUND({}, {d})", a[0]), Ty::Num),
                None => (
                    format!("(ROUND(({} / {})) * {})", a[0], a[1], a[1]),
                    Ty::Num,
                ),
            })
        }
        ("datetimenow", 0) => Some(("CURRENT_TIMESTAMP".into(), Ty::Unknown)),
        ("datetimetoday", 0) => Some(("CURRENT_DATE".into(), Ty::Unknown)),
        ("datetimeadd", 3) => match unit(&args[2]) {
            Some(u) => {
                let a = sqls(cx)?;
                Some((
                    format!("DATEADD({}, {}, {})", sql::string(&u), a[1], a[0]),
                    Ty::Unknown,
                ))
            }
            None => None,
        },
        ("datetimediff", 3) => match unit(&args[2]) {
            Some(u) => {
                let a = sqls(cx)?;
                Some((
                    format!("DATEDIFF({}, {}, {})", sql::string(&u), a[1], a[0]),
                    Ty::Num,
                ))
            }
            None => None,
        },
        _ => None,
    };
    if let Some(done) = known {
        return Ok(done);
    }
    // A function Konstruct does not translate keeps its arguments, so lineage still reaches them.
    let a = sqls(cx)?;
    let word: String = lower
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() {
                c.to_ascii_uppercase()
            } else {
                '_'
            }
        })
        .collect();
    Ok((format!("ALTERYX_{word}({})", a.join(", ")), Ty::Unknown))
}

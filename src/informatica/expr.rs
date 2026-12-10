//! The Informatica expression language as SQL.

use crate::flowsql::expr::{Expr, Kind, Lang, Op, parse};
use crate::flowsql::sql::{self, Quote};

/// What an expression needs from the transformation it is in.
pub struct Cx<'a> {
    pub quote: Quote,
    /// The SQL a port name stands for, or None where it is not a port.
    pub field: &'a dyn Fn(&str) -> Option<String>,
    /// The SQL of an unconnected lookup called with the SQL of its arguments, or None where it
    /// cannot be written.
    pub lookup: &'a dyn Fn(&str, &[String]) -> Option<String>,
}

/// The SQL of `text`.
///
/// # Errors
///
/// The text is not an Informatica expression.
pub fn translate(text: &str, cx: &Cx) -> Result<String, String> {
    let tree = parse(text, Lang::Informatica)?;
    emit(&tree, cx)
}

fn emit(e: &Expr, cx: &Cx) -> Result<String, String> {
    crate::stack::deeper(|| emit_inner(e, cx))
}

fn all(items: &[Expr], cx: &Cx) -> Result<Vec<String>, String> {
    items.iter().map(|i| emit(i, cx)).collect()
}

fn emit_inner(e: &Expr, cx: &Cx) -> Result<String, String> {
    Ok(match &e.kind {
        Kind::Num(n) => n.clone(),
        Kind::Str(s) => sql::string(s),
        Kind::Bool(b) => (if *b { "TRUE" } else { "FALSE" }).into(),
        Kind::Null => "NULL".into(),
        Kind::Field(name) => match (cx.field)(name) {
            Some(found) => found,
            None => match name.to_ascii_uppercase().as_str() {
                "SYSDATE" | "SESSSTARTTIME" | "SYSTIMESTAMP" | "SYSDATE_F" => {
                    "CURRENT_TIMESTAMP".into()
                }
                "*" => "*".into(),
                _ => sql::ident(name, cx.quote),
            },
        },
        Kind::Row(..) => return Err("another row is not read in an Informatica expression".into()),
        Kind::Param(name) => format!("INFA_PARAMETER({})", sql::string(name)),
        Kind::Neg(x) => format!("(-{})", emit(x, cx)?),
        Kind::Not(x) => format!("(NOT {})", emit(x, cx)?),
        Kind::Bin(op, l, r) => {
            let (ls, rs) = (emit(l, cx)?, emit(r, cx)?);
            let symbol = match op {
                Op::Add => "+",
                Op::Sub => "-",
                Op::Mul => "*",
                Op::Div => "/",
                Op::Rem => "%",
                Op::Concat => {
                    // A missing value is nothing to join, not the loss of the whole text.
                    let safe =
                        |e: &Expr| matches!(e.kind, Kind::Str(_) | Kind::Bin(Op::Concat, ..));
                    let side = |e: &Expr, text: &str| {
                        if safe(e) {
                            text.to_string()
                        } else {
                            format!("COALESCE({text}, '')")
                        }
                    };
                    return Ok(format!("({} || {})", side(l, &ls), side(r, &rs)));
                }
                Op::Eq => "=",
                Op::Ne => "<>",
                Op::Lt => "<",
                Op::Le => "<=",
                Op::Gt => ">",
                Op::Ge => ">=",
                Op::And => "AND",
                Op::Or => "OR",
            };
            format!("({ls} {symbol} {rs})")
        }
        Kind::In(v, items, negated) => format!(
            "({} {} ({}))",
            emit(v, cx)?,
            if *negated { "NOT IN" } else { "IN" },
            all(items, cx)?.join(", ")
        ),
        Kind::If(..) => return Err("IF is not an Informatica function".into()),
        Kind::Lookup(name, args) => {
            let args = all(args, cx)?;
            (cx.lookup)(name, &args)
                .unwrap_or_else(|| format!("INFA_LKP_{}({})", clean(name), args.join(", ")))
        }
        Kind::Call(name, args) => call(name, args, cx)?,
    })
}

fn clean(name: &str) -> String {
    name.chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() {
                c.to_ascii_uppercase()
            } else {
                '_'
            }
        })
        .collect()
}

/// A date part's code (`'DD'`, `'MM'`) as a word.
fn part(e: &Expr) -> Option<&'static str> {
    let Kind::Str(code) = &e.kind else {
        return None;
    };
    Some(match code.to_ascii_uppercase().as_str() {
        "Y" | "YY" | "YYY" | "YYYY" | "YEAR" => "year",
        "MM" | "MON" | "MONTH" => "month",
        "D" | "DD" | "DDD" | "DY" | "DAY" => "day",
        "HH" | "HH12" | "HH24" | "HOUR" => "hour",
        "MI" => "minute",
        "SS" => "second",
        _ => return None,
    })
}

fn call(name: &str, args: &[Expr], cx: &Cx) -> Result<String, String> {
    let lower = name.to_ascii_lowercase();
    let n = args.len();
    let a = all(args, cx)?;
    let plain = |function: &str| format!("{function}({})", a.join(", "));
    Ok(match (lower.as_str(), n) {
        ("iif", 2) => format!("CASE WHEN {} THEN {} END", a[0], a[1]),
        ("iif", 3) => format!("CASE WHEN {} THEN {} ELSE {} END", a[0], a[1], a[2]),
        ("decode", 3..) => {
            let searched = matches!(args[0].kind, Kind::Bool(true));
            let mut out = if searched {
                "CASE".to_string()
            } else {
                format!("CASE {}", a[0])
            };
            let pairs = (n - 1) / 2;
            for i in 0..pairs {
                out.push_str(&format!(" WHEN {} THEN {}", a[1 + 2 * i], a[2 + 2 * i]));
            }
            if n.is_multiple_of(2) {
                out.push_str(&format!(" ELSE {}", a[n - 1]));
            }
            out.push_str(" END");
            out
        }
        ("isnull", 1) => format!("({} IS NULL)", a[0]),
        ("is_spaces", 1) => format!("(TRIM({0}) = '' AND {0} IS NOT NULL)", a[0]),
        ("to_char", 1) => format!("CAST({} AS VARCHAR)", a[0]),
        ("to_char", 2) => plain("TO_CHAR"),
        ("to_date", 1 | 2) => plain("TO_DATE"),
        ("to_integer" | "to_bigint", 1) => format!("CAST({} AS BIGINT)", a[0]),
        ("to_float", 1) => format!("CAST({} AS DOUBLE)", a[0]),
        ("to_decimal", 1) => format!("CAST({} AS DECIMAL)", a[0]),
        ("to_decimal", 2) => match &args[1].kind {
            Kind::Num(scale) => format!("CAST({} AS DECIMAL(38, {scale}))", a[0]),
            _ => format!("CAST({} AS DECIMAL)", a[0]),
        },
        ("ltrim", 1 | 2) => plain("LTRIM"),
        ("rtrim", 1 | 2) => plain("RTRIM"),
        // The first character is 1, and a start of 0 is read as 1.
        ("substr", 2 | 3) if matches!(&args[1].kind, Kind::Num(n) if n == "0") => {
            let rest: Vec<&str> = std::iter::once(a[0].as_str())
                .chain(["1"])
                .chain(a.iter().skip(2).map(String::as_str))
                .collect();
            format!("SUBSTRING({})", rest.join(", "))
        }
        ("substr", 2 | 3) => plain("SUBSTRING"),
        ("instr", 2..) => plain("INSTR"),
        ("length" | "upper" | "lower" | "initcap" | "reverse", 1) => {
            plain(&lower.to_ascii_uppercase())
        }
        ("lpad" | "rpad", 2 | 3) => plain(&lower.to_ascii_uppercase()),
        ("replacestr", 4) => format!("REPLACE({}, {}, {})", a[1], a[2], a[3]),
        ("replacechr", 4) => format!("REPLACE({}, {}, {})", a[1], a[2], a[3]),
        ("reg_replace", 3 | 4) => format!("REGEXP_REPLACE({}, {}, {})", a[0], a[1], a[2]),
        ("reg_match", 2) => plain("REGEXP_LIKE"),
        ("concat", 2) => format!("(COALESCE({}, '') || COALESCE({}, ''))", a[0], a[1]),
        ("abs" | "ceil" | "floor" | "sqrt" | "exp" | "sign", 1) => {
            plain(&lower.to_ascii_uppercase())
        }
        ("round" | "trunc", 1 | 2) => plain(&lower.to_ascii_uppercase()),
        ("power", 2) => plain("POWER"),
        ("mod", 2) => plain("MOD"),
        ("ln", 1) => plain("LN"),
        ("log", 2) => plain("LOG"),
        ("sysdate" | "sysdate_f" | "sessstarttime" | "systimestamp", 0..=1) => {
            "CURRENT_TIMESTAMP".into()
        }
        ("add_to_date", 3) => match part(&args[1]) {
            Some(p) => format!("DATEADD({}, {}, {})", sql::string(p), a[2], a[0]),
            None => plain("INFA_ADD_TO_DATE"),
        },
        ("date_diff", 3) => match part(&args[2]) {
            Some(p) => format!("DATEDIFF({}, {}, {})", sql::string(p), a[1], a[0]),
            None => plain("INFA_DATE_DIFF"),
        },
        (
            "sum" | "avg" | "min" | "max" | "median" | "stddev" | "variance" | "first" | "last",
            1,
        ) => {
            let word = match lower.as_str() {
                // Which row is first or last is the order of the rows, which is not known.
                "first" | "last" => format!("INFA_{}", lower.to_ascii_uppercase()),
                "variance" => "VARIANCE".to_string(),
                other => other.to_ascii_uppercase(),
            };
            format!("{word}({})", a[0])
        }
        (
            "sum" | "avg" | "min" | "max" | "median" | "stddev" | "variance" | "first" | "last",
            2,
        ) => {
            let word = match lower.as_str() {
                "first" | "last" => format!("INFA_{}", lower.to_ascii_uppercase()),
                other => other.to_ascii_uppercase(),
            };
            format!("{word}(CASE WHEN {} THEN {} END)", a[1], a[0])
        }
        ("count", 1) => format!("COUNT({})", a[0]),
        ("count", 2) => format!(
            "COUNT(CASE WHEN {} THEN {} END)",
            a[1],
            if a[0] == "*" {
                "1".to_string()
            } else {
                a[0].clone()
            }
        ),
        // A function that is not translated keeps its arguments, so lineage still reaches them.
        _ => format!("INFA_{}({})", clean(name), a.join(", ")),
    })
}

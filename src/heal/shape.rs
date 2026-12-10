//! The SQL that turns a twin of the old shape of a source table into one of the new shape.
//!
//! The old project runs over the twin as it was drawn, and the healed project over the same twin
//! after these statements, so that both read the same rows. A rename renames, a replacement fills
//! the new column by inverting the arithmetic that says what the old one was, a moved column is
//! put on the table it moved to (after the twin has been made to hold what a moved column must:
//! one value for each key), and a recoded value is recoded in the rows. What a twin must satisfy for
//! the change to mean anything (a unique key on the table a column moves to, a new column that is not
//! already there) is returned as checks, each a query that must give 0.

use super::grammar::{Expr, Literal};
use super::rewrite::{Change, How};

/// A table of the twin: its name as the twin writes it (`schema.table`), and its columns with
/// their DuckDB types.
#[derive(Clone, Debug)]
pub struct Table {
    pub name: String,
    pub columns: Vec<(String, String)>,
}

/// A change with the twin's tables it is made on.
#[derive(Clone, Debug)]
pub struct Shaped {
    pub change: Change,
    pub table: String,
    pub target: Option<String>,
}

/// A query on the twin of the old shape that must give 0 for the change to mean anything, or
/// that counts what a statement touches.
#[derive(Clone, Debug)]
pub struct Check {
    pub sql: String,
    pub message: String,
    /// The statement of the change it belongs to.
    pub statement: usize,
}

/// Something the twin is made to satisfy for a statement, so that the proof says what it says.
#[derive(Clone, Debug)]
pub struct Assumption {
    pub statement: usize,
    pub text: String,
}

#[derive(Clone, Debug, Default)]
pub struct Transform {
    /// Run on the twin before either project reads it, so that both read the same rows.
    pub before: Vec<String>,
    /// Run after, to give the new shape.
    pub after: Vec<String>,
    pub checks: Vec<Check>,
    pub assumptions: Vec<Assumption>,
    /// Queries that count the rows of the old twin that the change touches: a proof over a twin
    /// with none says nothing about the change.
    pub coverage: Vec<Check>,
}

fn quote(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

fn qualified(table: &str) -> String {
    table.split('.').map(quote).collect::<Vec<_>>().join(".")
}

fn number(text: &str) -> Option<f64> {
    text.parse().ok()
}

fn has(e: &Expr, name: &str) -> bool {
    e.count(name) > 0
}

/// The expression for the new column `name` in terms of `y`, the old column, given `y = expr`.
///
/// # Errors
/// When the new column is read twice, or the arithmetic cannot be undone (a division by zero).
pub fn invert(expr: &Expr, name: &str, y: Expr) -> Result<Expr, String> {
    match expr {
        Expr::Column(_) => Ok(y),
        Expr::Number(_) => Err("the expression holds no column to solve for".into()),
        Expr::Negate(inner) => invert(inner, name, Expr::Negate(Box::new(y))),
        Expr::Binary(l, op, r) => {
            let (left, right) = (has(l, name), has(r, name));
            if left && right {
                return Err(format!(
                    "{name} is read twice in the expression, which cannot be undone"
                ));
            }
            let (x_side, k, k_left) = if left { (l, r, false) } else { (r, l, true) };
            if !k.reads().is_empty() {
                return Err("the expression reads another column besides the new one".into());
            }
            let zero = matches!(&**k, Expr::Number(n) if number(n) == Some(0.0));
            if zero && *op == '/' {
                return Err(if k_left {
                    "0 divided by the new column gives 0 whatever it holds, so the old value cannot be recovered".into()
                } else {
                    "the expression divides by zero".into()
                });
            }
            let wrap = |e: Expr| Box::new(e);
            let solved = match (op, k_left) {
                ('+', _) => Expr::Binary(wrap(y), '-', k.clone()),
                ('-', false) => Expr::Binary(wrap(y), '+', k.clone()),
                ('-', true) => Expr::Binary(k.clone(), '-', wrap(y)),
                ('*', _) | ('/', false) => {
                    if zero {
                        return Err("a multiplication by zero cannot be undone".into());
                    }
                    if *op == '*' {
                        Expr::Binary(wrap(y), '/', k.clone())
                    } else {
                        Expr::Binary(wrap(y), '*', k.clone())
                    }
                }
                ('/', true) => Expr::Binary(k.clone(), '/', wrap(y)),
                _ => return Err(format!("'{op}' cannot be undone")),
            };
            invert(x_side, name, solved)
        }
    }
}

fn table<'a>(tables: &'a [Table], name: &str) -> Result<&'a Table, String> {
    tables
        .iter()
        .find(|t| t.name.eq_ignore_ascii_case(name))
        .ok_or_else(|| format!("the twin has no table {name}"))
}

fn column<'a>(t: &'a Table, name: &str) -> Result<&'a (String, String), String> {
    t.columns
        .iter()
        .find(|c| c.0.eq_ignore_ascii_case(name))
        .ok_or_else(|| format!("{} has no column {name} in the twin", t.name))
}

fn absent(t: &Table, name: &str) -> Result<(), String> {
    if t.columns.iter().any(|c| c.0.eq_ignore_ascii_case(name)) {
        return Err(format!(
            "{} already has a column {name}, so it is not new",
            t.name
        ));
    }
    Ok(())
}

/// The statements and checks for `changes`, over `tables` as the twin draws them.
///
/// # Errors
/// What the twin cannot be made to hold, in words.
pub fn transform(changes: &[Shaped], tables: &[Table]) -> Result<Transform, String> {
    let mut out = Transform::default();
    for (index, shaped) in changes.iter().enumerate() {
        let t = table(tables, &shaped.table)?;
        let col = &shaped.change.column;
        let (old_name, old_type) = column(t, col)?.clone();
        let tq = qualified(&t.name);
        let held = match &shaped.change.how {
            How::Recode { from, .. } => format!("{} = {}", quote(&old_name), from.sql()),
            _ => format!("{} IS NOT NULL", quote(&old_name)),
        };
        out.coverage.push(Check {
            sql: format!("SELECT count(*) FROM {tq} WHERE {held}"),
            message: format!("{}.{old_name}", t.name),
            statement: index,
        });
        match &shaped.change.how {
            How::Rename { to, .. } => {
                absent(t, to)?;
                out.after.push(format!(
                    "ALTER TABLE {tq} RENAME COLUMN {} TO {}",
                    quote(&old_name),
                    quote(to)
                ));
            }
            How::Replace { expr, .. } => {
                let reads = expr.reads();
                if reads.len() != 1 {
                    return Err(format!(
                        "{col} is replaced by an expression of {} columns, and a twin can be filled from the old column for one new column only",
                        reads.len()
                    ));
                }
                absent(t, &reads[0])?;
                let inverse = invert(expr, &reads[0], Expr::Column(old_name.clone()))?;
                let inverse_sql = inverse.sql(&quote, false, None);
                // A column the old one is divided out of (`amount_cents / 100`) holds whole
                // numbers: the twin draws it as an integer, which is what a dialect that truncates
                // integer division then does arithmetic on.
                let whole = expr.divides_whole(&reads[0]);
                let value = if whole {
                    let guard = format!("CAST({inverse_sql} AS DOUBLE)");
                    out.checks.push(Check {
                        sql: format!(
                            "SELECT count(*) FROM {tq} WHERE {guard} IS NOT NULL AND {guard} <> round({guard})"
                        ),
                        message: format!(
                            "the values of {} in the twin are not whole numbers of {}, which the change says is an integer",
                            quote(&old_name),
                            quote(&reads[0])
                        ),
                        statement: index,
                    });
                    format!("CAST(round({inverse_sql}) AS BIGINT)")
                } else {
                    inverse_sql
                };
                out.assumptions.push(Assumption {
                    statement: index,
                    text: format!(
                        "{} holds in {} what {} held, in other units: {} is {}{}",
                        reads[0],
                        t.name,
                        old_name,
                        reads[0],
                        inverse.sql(&|c| c.to_string(), false, None),
                        if whole { ", an integer" } else { "" }
                    ),
                });
                out.after.push(format!(
                    "CREATE OR REPLACE TABLE {tq} AS SELECT * EXCLUDE ({}), {value} AS {} FROM {tq}",
                    quote(&old_name),
                    quote(&reads[0])
                ));
            }
            How::Move {
                target_column,
                via,
                target_via,
                ..
            } => {
                let target = shaped
                    .target
                    .as_deref()
                    .ok_or_else(|| "a move has no target table in the twin".to_string())?;
                let d = table(tables, target)?;
                let (via_name, _) = column(t, via)?.clone();
                let (dvia_name, _) = column(d, target_via)?.clone();
                absent(d, target_column)?;
                let dq = qualified(&d.name);
                let (c, k, dk) = (quote(&old_name), quote(&via_name), quote(&dvia_name));
                out.checks.push(Check {
                    sql: format!(
                        "SELECT count(*) - count(DISTINCT {dk}) FROM {dq} WHERE {dk} IS NOT NULL"
                    ),
                    message: format!(
                        "{} is not unique in {}, so a column cannot be moved there by it",
                        dvia_name, d.name
                    ),
                    statement: index,
                });
                out.assumptions.push(Assumption {
                    statement: index,
                    text: format!(
                        "{dvia_name} is unique in {}, so each key names one row of it, and every row of {} with the same {via_name} holds the same {old_name}",
                        d.name, t.name
                    ),
                });
                out.before.push(format!(
                    "UPDATE {tq} SET {c} = NULL WHERE {k} IS NULL OR {k} NOT IN (SELECT {dk} FROM {dq} WHERE {dk} IS NOT NULL)"
                ));
                let per_key = format!(
                    "SELECT {k} AS k, min({c}) AS v FROM {tq} WHERE {c} IS NOT NULL AND {k} IS NOT NULL GROUP BY {k}"
                );
                out.before.push(format!(
                    "UPDATE {tq} SET {c} = d.v FROM ({per_key}) AS d WHERE {tq}.{k} = d.k"
                ));
                out.after.push(format!(
                    "CREATE OR REPLACE TABLE {dq} AS SELECT t.*, d.v AS {} FROM {dq} AS t LEFT JOIN ({per_key}) AS d ON t.{dk} = d.k",
                    quote(target_column)
                ));
                out.after.push(format!("ALTER TABLE {tq} DROP COLUMN {c}"));
            }
            How::Recode { from, to } => {
                let text = old_type.to_ascii_uppercase().starts_with("VARCHAR");
                if matches!(from, Literal::Text(_)) != text {
                    return Err(format!(
                        "{col} is {old_type} in the twin, and the values to recode are {}",
                        if text { "numbers" } else { "text" }
                    ));
                }
                let c = quote(&old_name);
                out.checks.push(Check {
                    sql: format!("SELECT count(*) FROM {tq} WHERE {c} = {}", to.sql()),
                    message: format!(
                        "{} already holds {} in the twin, so the new value is not new",
                        t.name,
                        to.sql()
                    ),
                    statement: index,
                });
                out.assumptions.push(Assumption {
                    statement: index,
                    text: format!(
                        "no row of {} holds {} before the change, so the new value only comes from the old one",
                        t.name,
                        to.sql()
                    ),
                });
                out.after.push(format!(
                    "UPDATE {tq} SET {c} = {} WHERE {c} = {}",
                    to.sql(),
                    from.sql()
                ));
            }
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::heal::grammar::{Statement, parse};

    fn expr(text: &str) -> Expr {
        match parse(&format!("t.a.b = {text}")).expect("parses").remove(0) {
            Statement::Replace { expr, .. } => expr,
            other => panic!("{other:?}"),
        }
    }

    fn inverse(text: &str, name: &str) -> String {
        invert(&expr(text), name, Expr::Column("y".into()))
            .expect("inverts")
            .sql(&|c| c.to_string(), false, None)
    }

    #[test]
    fn arithmetic_is_undone_from_the_outside_in() {
        assert_eq!(inverse("x / 100", "x"), "y * 100");
        assert_eq!(inverse("x * 100 + 5", "x"), "(y - 5) / 100");
        assert_eq!(inverse("10 - x", "x"), "10 - y");
        assert_eq!(inverse("100 / x", "x"), "100 / y");
        assert_eq!(inverse("-(x - 1)", "x"), "-y + 1");
    }

    #[test]
    fn what_cannot_be_undone_is_refused() {
        let y = || Expr::Column("y".into());
        assert!(invert(&expr("x * x"), "x", y()).is_err());
        assert!(invert(&expr("x * 0"), "x", y()).is_err());
        assert!(invert(&expr("x + z"), "x", y()).is_err());
    }

    fn twin() -> Vec<Table> {
        let t = |name: &str, cols: &[(&str, &str)]| Table {
            name: name.into(),
            columns: cols.iter().map(|c| (c.0.into(), c.1.into())).collect(),
        };
        vec![
            t(
                "raw.orders",
                &[
                    ("order_id", "BIGINT"),
                    ("customer_id", "BIGINT"),
                    ("status", "VARCHAR"),
                    ("amount", "DECIMAL(12,2)"),
                    ("email", "VARCHAR"),
                ],
            ),
            t("raw.customers", &[("customer_id", "BIGINT")]),
        ]
    }

    fn shaped(how: How, column: &str, target: Option<&str>) -> Shaped {
        Shaped {
            change: Change {
                table: vec!["raw".into(), "orders".into()],
                column: column.into(),
                how,
            },
            table: "raw.orders".into(),
            target: target.map(str::to_string),
        }
    }

    #[test]
    fn each_kind_of_change_gives_its_statements() {
        let t = twin();
        let r = transform(
            &[shaped(
                How::Rename {
                    to: "total".into(),
                    quoted: false,
                    written: None,
                },
                "amount",
                None,
            )],
            &t,
        )
        .expect("renames");
        assert_eq!(
            r.after,
            vec![r#"ALTER TABLE "raw"."orders" RENAME COLUMN "amount" TO "total""#]
        );
        let r = transform(
            &[shaped(
                How::Replace {
                    expr: expr("amount_cents / 100"),
                    cast: None,
                },
                "amount",
                None,
            )],
            &t,
        )
        .expect("replaces");
        assert_eq!(
            r.after,
            vec![
                r#"CREATE OR REPLACE TABLE "raw"."orders" AS SELECT * EXCLUDE ("amount"), CAST(round("amount" * 100) AS BIGINT) AS "amount_cents" FROM "raw"."orders""#
            ]
        );
        let r = transform(
            &[shaped(
                How::Recode {
                    from: Literal::Text("a".into()),
                    to: Literal::Text("b".into()),
                },
                "status",
                None,
            )],
            &t,
        )
        .expect("recodes");
        assert!(
            r.after[0]
                .starts_with(r#"UPDATE "raw"."orders" SET "status" = 'b' WHERE "status" = 'a'"#)
        );
        assert_eq!(r.checks.len(), 1);
        let r = transform(
            &[shaped(
                How::Move {
                    target: vec!["raw".into(), "customers".into()],
                    target_column: "email".into(),
                    via: "customer_id".into(),
                    target_via: "customer_id".into(),
                },
                "email",
                Some("raw.customers"),
            )],
            &t,
        )
        .expect("moves");
        assert_eq!((r.before.len(), r.after.len(), r.checks.len()), (2, 2, 1));
    }

    #[test]
    fn a_twin_that_cannot_hold_the_change_says_why() {
        let t = twin();
        let bad = [
            shaped(
                How::Rename {
                    to: "status".into(),
                    quoted: false,
                    written: None,
                },
                "amount",
                None,
            ),
            shaped(
                How::Rename {
                    to: "x".into(),
                    quoted: false,
                    written: None,
                },
                "nope",
                None,
            ),
            shaped(
                How::Recode {
                    from: Literal::Number("1".into()),
                    to: Literal::Number("2".into()),
                },
                "status",
                None,
            ),
        ];
        for s in bad {
            assert!(transform(&[s], &t).is_err());
        }
    }

    #[test]
    fn a_column_divided_out_of_the_old_one_is_drawn_as_an_integer_and_the_twin_is_checked() {
        let r = transform(
            &[shaped(
                How::Replace {
                    expr: expr("amount_cents / 100"),
                    cast: None,
                },
                "amount",
                None,
            )],
            &twin(),
        )
        .expect("replaces");
        assert!(r.after[0].contains("AS BIGINT) AS \"amount_cents\""));
        assert_eq!(r.checks.len(), 1);
        assert!(r.checks[0].message.contains("whole numbers"));
        assert!(r.assumptions[0].text.contains("an integer"));
        // A scale that is not a division of the column itself stays as it is.
        let r = transform(
            &[shaped(
                How::Replace {
                    expr: expr("amount_cents * 0.01"),
                    cast: None,
                },
                "amount",
                None,
            )],
            &twin(),
        )
        .expect("replaces");
        assert!(r.checks.is_empty() && !r.after[0].contains("BIGINT"));
    }

    #[test]
    fn a_quotient_that_cannot_be_undone_is_refused() {
        let y = || Expr::Column("y".into());
        assert!(invert(&expr("0 / x"), "x", y()).is_err());
        assert!(invert(&expr("x / 0"), "x", y()).is_err());
    }

    #[test]
    fn every_statement_states_what_the_twin_is_made_to_satisfy() {
        let r = transform(
            &[shaped(
                How::Recode {
                    from: Literal::Text("a".into()),
                    to: Literal::Text("b".into()),
                },
                "status",
                None,
            )],
            &twin(),
        )
        .expect("recodes");
        assert_eq!(r.assumptions.len(), 1);
        assert_eq!(r.assumptions[0].statement, 0);
        assert!(r.assumptions[0].text.contains("'b'"));
        assert_eq!(r.coverage[0].statement, 0);
    }
}

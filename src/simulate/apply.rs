//! Applying an intervention to a drawn twin.
//!
//! Every change is made on the drawn columns and is exact: a factor on a number is a rational
//! (`1.05` is 105/100) applied to its integer units and rounded half away from zero, a share of
//! rows is the whole number of rows nearest to it, taken in the order of a hash of the row under
//! the seed, and a change that cannot be made exactly (a key, a value outside a column's range, a
//! condition that selects nothing, two dates left out of the order the data keeps) is an error
//! that says why. Rows taken out take the rows that refer to them through the plan's foreign keys,
//! and the totals the plan keeps (a parent column that is the sum of its children) are made again.

use std::cmp::Ordering;
use std::collections::HashSet;

use serde_json::{Value, json};

use super::grammar::{Arith, Change, Cmp, Condition, Dec, Literal, Statement, Test};
use crate::twin::generate::{Data, Drawn, DrawnTable, Twin, apply_conserves};
use crate::twin::plan::{Plan, Spec, parse_day};
use crate::twin::rng::Stream;

/// The most rows an intervention may add to a table.
const MAX_ADDED: u128 = 100_000_000;
/// The most rows a table may have once rows are added.
const MAX_ROWS: u64 = 4_000_000_000;
const MAX_DECIMAL_UNITS: i128 = 1_000_000_000_000_000_000;

/// The most a twin may hold once the statements have run, which no statement may be allowed past
/// (a share of a table is a number of rows the caller never drew).
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Limits {
    /// Rows, in all the tables.
    pub rows: u64,
    /// Values, in all the tables (a row of a table is one for each of its columns).
    pub cells: u64,
}

impl Limits {
    pub fn none() -> Self {
        Self {
            rows: u64::MAX,
            cells: u64::MAX,
        }
    }
}

/// What a statement names, once the caller has resolved it against the plan.
#[derive(Clone, Debug, PartialEq)]
pub struct Target {
    pub table: String,
    pub column: Option<String>,
}

/// What one statement did.
#[derive(Clone, Debug, PartialEq)]
pub struct Step {
    pub text: String,
    pub table: String,
    pub column: Option<String>,
    /// The rows the conditions select (those with a value, for a change of values).
    pub matched: u64,
    /// The rows the share chose of them.
    pub selected: u64,
    /// The rows whose value is not what it was, or that were taken out or added.
    pub changed: u64,
    /// The rows taken out of each table, in the plan's order: the table itself and, through the
    /// foreign keys, the tables that refer to it.
    pub dropped: Vec<(String, u64)>,
    pub note: Option<String>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Report {
    pub steps: Vec<Step>,
    /// Each table's rows before and after, for the tables that changed.
    pub tables: Vec<(String, u64, u64)>,
    /// For each column a statement names, the rows whose value at the end differs from the drawn
    /// twin, among the rows that are still there: statements that undo each other leave none
    /// (`*= 2` then `*= 0.5`), and rows taken out or added are row changes, not changes of value.
    pub net: Vec<(String, String, u64)>,
}

impl Report {
    pub fn to_json(&self) -> Value {
        json!({
            "steps": self.steps.iter().map(|s| json!({
                "statement": s.text,
                "table": s.table,
                "column": s.column,
                "matched": s.matched,
                "selected": s.selected,
                "changed": s.changed,
                "dropped": s.dropped.iter().map(|(t, n)| json!({"table": t, "rows": n})).collect::<Vec<_>>(),
                "note": s.note,
            })).collect::<Vec<_>>(),
            "tables": self.tables.iter().map(|(t, b, a)| json!({"table": t, "before": b, "after": a})).collect::<Vec<_>>(),
            "net": self.net.iter().map(|(t, c, n)| json!({"table": t, "column": c, "rows": n})).collect::<Vec<_>>(),
        })
    }
}

fn table_at(plan: &Plan, name: &str) -> Result<usize, String> {
    plan.tables
        .iter()
        .position(|t| t.name == name)
        .ok_or_else(|| format!("the twin has no table {name}"))
}

fn column_at(table: &DrawnTable, name: &str) -> Result<usize, String> {
    table
        .columns
        .iter()
        .position(|c| c.name == name)
        .ok_or_else(|| {
            let names: Vec<&str> = table.columns.iter().map(|c| c.name.as_str()).collect();
            format!(
                "{} has no column {name}; it has {}",
                table.name,
                names.join(", ")
            )
        })
}

fn kind(data: &Data) -> &'static str {
    match data {
        Data::Ids { .. } => "a key",
        Data::Int(_) => "whole numbers",
        Data::Decimal { .. } => "decimal numbers",
        Data::Float(_) => "numbers",
        Data::Dict { .. } => "a category",
        Data::Pattern { .. } => "text",
        Data::Flag(_) => "true or false",
        Data::Day(_) => "dates",
        Data::Moment(_) => "timestamps",
    }
}

fn is_null(column: &Drawn, row: usize) -> bool {
    column.nulls.as_ref().is_some_and(|n| n[row] != 0)
}

/// `10^n` as an integer, when it fits.
fn pow10(n: u32) -> Option<i128> {
    10i128.checked_pow(n)
}

/// Compare a number held as `units` with `scale` decimals to a literal, exactly.
fn compare_decimal(units: i128, scale: u32, literal: Dec) -> Result<Ordering, String> {
    let common = scale.max(literal.scale);
    let left = pow10(common - scale).and_then(|f| units.checked_mul(f));
    let right = pow10(common - literal.scale).and_then(|f| literal.mantissa.checked_mul(f));
    match (left, right) {
        (Some(l), Some(r)) => Ok(l.cmp(&r)),
        _ => Err("a number in a condition is too large to compare".to_string()),
    }
}

fn holds(cmp: Cmp, order: Ordering) -> bool {
    match cmp {
        Cmp::Eq => order == Ordering::Equal,
        Cmp::Ne => order != Ordering::Equal,
        Cmp::Lt => order == Ordering::Less,
        Cmp::Le => order != Ordering::Greater,
        Cmp::Gt => order == Ordering::Greater,
        Cmp::Ge => order != Ordering::Less,
    }
}

fn moment_of(text: &str) -> Result<i64, String> {
    let bad = || format!("{text} is not a timestamp written YYYY-MM-DD or YYYY-MM-DD HH:MM:SS");
    let (date, time) = match text.split_once([' ', 'T']) {
        Some((d, t)) => (d, Some(t)),
        None => (text, None),
    };
    let day = parse_day(date).map_err(|_| bad())?;
    let mut seconds = 0i64;
    if let Some(time) = time {
        let parts: Vec<&str> = time.split(':').collect();
        if parts.len() != 3 {
            return Err(bad());
        }
        let n: Vec<i64> = parts
            .iter()
            .map(|p| p.parse::<i64>().map_err(|_| bad()))
            .collect::<Result<_, _>>()?;
        if !(0..24).contains(&n[0]) || !(0..60).contains(&n[1]) || !(0..60).contains(&n[2]) {
            return Err(bad());
        }
        seconds = n[0] * 3_600 + n[1] * 60 + n[2];
    }
    Ok(day * 86_400 + seconds)
}

/// The rows of `column` that pass `condition`.
fn test_column(
    column: &Drawn,
    rows: usize,
    condition: &Condition,
    table: &str,
) -> Result<Vec<bool>, String> {
    let name = &condition.column;
    let wrong = |what: &str| format!("{table}.{name} holds {}; {what}", kind(&column.data));
    if let Test::IsNull(wanted) = condition.test {
        return Ok((0..rows).map(|r| is_null(column, r) == wanted).collect());
    }
    // One test of one value, whatever the column holds, for a comparison or each of a list.
    let one = |cmp: Cmp, literal: &Literal| -> Result<Vec<bool>, String> {
        let mut out = vec![false; rows];
        match (&column.data, literal) {
            (Data::Int(v), Literal::Number(d))
            | (
                Data::Ids {
                    values: v,
                    text: None,
                },
                Literal::Number(d),
            ) => {
                for (r, &x) in v.iter().enumerate() {
                    out[r] =
                        !is_null(column, r) && holds(cmp, compare_decimal(i128::from(x), 0, *d)?);
                }
            }
            (Data::Decimal { scale, units }, Literal::Number(d)) => {
                for (r, &x) in units.iter().enumerate() {
                    out[r] = !is_null(column, r)
                        && holds(cmp, compare_decimal(i128::from(x), u32::from(*scale), *d)?);
                }
            }
            (Data::Float(v), Literal::Number(d)) => {
                let lit = d.float();
                for (r, &x) in v.iter().enumerate() {
                    out[r] =
                        !is_null(column, r) && x.partial_cmp(&lit).is_some_and(|o| holds(cmp, o));
                }
            }
            (Data::Dict { codes, dict }, Literal::Text(t)) => {
                if !matches!(cmp, Cmp::Eq | Cmp::Ne) {
                    return Err(wrong("compare it with = or !="));
                }
                let at = dict.iter().position(|v| v == t);
                for (r, &c) in codes.iter().enumerate() {
                    let same = at == Some(c as usize);
                    out[r] = !is_null(column, r) && (same == (cmp == Cmp::Eq));
                }
            }
            (Data::Pattern { prefix, indexes }, Literal::Text(t)) => {
                if !matches!(cmp, Cmp::Eq | Cmp::Ne) {
                    return Err(wrong("compare it with = or !="));
                }
                for (r, &i) in indexes.iter().enumerate() {
                    let same = *t == format!("{prefix}_{i}");
                    out[r] = !is_null(column, r) && (same == (cmp == Cmp::Eq));
                }
            }
            (
                Data::Ids {
                    values,
                    text: Some(k),
                },
                Literal::Text(t),
            ) => {
                if !matches!(cmp, Cmp::Eq | Cmp::Ne) {
                    return Err(wrong("compare it with = or !="));
                }
                for (r, &x) in values.iter().enumerate() {
                    let same = *t == format!("{}{:0>w$}", k.prefix, x.unsigned_abs(), w = k.width);
                    out[r] = !is_null(column, r) && (same == (cmp == Cmp::Eq));
                }
            }
            (Data::Flag(v), Literal::Bool(b)) => {
                if !matches!(cmp, Cmp::Eq | Cmp::Ne) {
                    return Err(wrong("compare it with = or !="));
                }
                for (r, &x) in v.iter().enumerate() {
                    out[r] = !is_null(column, r) && (((x == 1) == *b) == (cmp == Cmp::Eq));
                }
            }
            (Data::Day(v), Literal::Text(t)) => {
                let day = parse_day(t)?;
                for (r, &x) in v.iter().enumerate() {
                    out[r] = !is_null(column, r) && holds(cmp, i64::from(x).cmp(&day));
                }
            }
            (Data::Moment(v), Literal::Text(t)) => {
                let at = moment_of(t)?;
                for (r, &x) in v.iter().enumerate() {
                    out[r] = !is_null(column, r) && holds(cmp, x.cmp(&at));
                }
            }
            (
                Data::Int(_) | Data::Decimal { .. } | Data::Float(_) | Data::Ids { text: None, .. },
                _,
            ) => {
                return Err(wrong("compare it with a number"));
            }
            (Data::Dict { .. } | Data::Pattern { .. } | Data::Ids { .. }, _) => {
                return Err(wrong("compare it with a quoted text"));
            }
            (Data::Flag(_), _) => return Err(wrong("compare it with true or false")),
            (Data::Day(_) | Data::Moment(_), _) => {
                return Err(wrong("compare it with a quoted date, as in '2024-03-01'"));
            }
        }
        Ok(out)
    };
    match &condition.test {
        Test::Compare(cmp, literal) => one(*cmp, literal),
        Test::In(values) => {
            let mut out = vec![false; rows];
            for literal in values {
                for (slot, hit) in out.iter_mut().zip(one(Cmp::Eq, literal)?) {
                    *slot |= hit;
                }
            }
            Ok(out)
        }
        Test::IsNull(_) => unreachable!("a null test returned above"),
    }
}

/// The rows of `table` that pass every condition.
fn select(table: &DrawnTable, conditions: &[Condition]) -> Result<Vec<bool>, String> {
    let rows = usize::try_from(table.rows).map_err(|_| "a table has too many rows".to_string())?;
    let mut mask = vec![true; rows];
    for condition in conditions {
        let at = column_at(table, &condition.column)?;
        for (slot, hit) in mask.iter_mut().zip(test_column(
            &table.columns[at],
            rows,
            condition,
            &table.name,
        )?) {
            *slot &= hit;
        }
    }
    Ok(mask)
}

/// `matched * share`, rounded half up.
fn count_of(matched: usize, share: (u128, u128)) -> u128 {
    let (numerator, denominator) = share;
    (2 * matched as u128 * numerator + denominator) / (2 * denominator)
}

/// The rows of `mask` in the order of a hash of the row under the stream.
fn hashed(stream: Stream, mask: &[bool]) -> Vec<usize> {
    let mut rows: Vec<(u64, usize)> = mask
        .iter()
        .enumerate()
        .filter(|&(_, &m)| m)
        .map(|(r, _)| (stream.bits(r as u64), r))
        .collect();
    rows.sort_unstable();
    rows.into_iter().map(|(_, r)| r).collect()
}

/// A share of the rows of `mask`: the whole number of them nearest to it, those that come first
/// by their hash.
fn chosen(stream: Stream, mask: &[bool], share: (u128, u128)) -> Vec<bool> {
    let matched = mask.iter().filter(|&&m| m).count();
    let wanted = usize::try_from(count_of(matched, share)).unwrap_or(usize::MAX);
    if wanted >= matched {
        return mask.to_vec();
    }
    let mut out = vec![false; mask.len()];
    for r in hashed(stream, mask).into_iter().take(wanted) {
        out[r] = true;
    }
    out
}

fn counted(mask: &[bool]) -> u64 {
    mask.iter().filter(|&&m| m).count() as u64
}

/// `numerator / denominator` rounded half away from zero.
fn round_div(numerator: i128, denominator: i128) -> i128 {
    let quotient = numerator / denominator;
    let remainder = numerator % denominator;
    if 2 * remainder.abs() >= denominator {
        quotient + numerator.signum()
    } else {
        quotient
    }
}

fn arithmetic(units: i128, scale: u32, arith: Arith, by: Dec) -> Result<i128, String> {
    let too_fine = || {
        format!(
            "the column has {scale} decimals, so a number of {} decimals cannot be added to it or set exactly",
            by.scale
        )
    };
    match arith {
        Arith::Mul => {
            let factor = pow10(by.scale).ok_or("a factor has too many decimals")?;
            units
                .checked_mul(by.mantissa)
                .map(|n| round_div(n, factor))
                .ok_or_else(|| "a value overflows".to_string())
        }
        Arith::Add => by
            .at(scale)
            .and_then(|d| units.checked_add(d))
            .ok_or_else(too_fine),
        Arith::Sub => by
            .at(scale)
            .and_then(|d| units.checked_sub(d))
            .ok_or_else(too_fine),
        Arith::Set => by.at(scale).ok_or_else(too_fine),
    }
}

/// Returns the rows whose value is not what it was.
fn scale_values(column: &mut Drawn, chosen: &[bool], arith: Arith, by: Dec) -> Result<u64, String> {
    let mut changed = 0u64;
    let nulls = column.nulls.clone();
    let live = |r: usize| chosen[r] && nulls.as_ref().is_none_or(|n| n[r] == 0);
    match &mut column.data {
        Data::Int(v) => {
            for (r, x) in v.iter_mut().enumerate() {
                if live(r) {
                    let next = i64::try_from(arithmetic(i128::from(*x), 0, arith, by)?)
                        .map_err(|_| "a whole number leaves the range of a BIGINT".to_string())?;
                    changed += u64::from(next != *x);
                    *x = next;
                }
            }
        }
        Data::Decimal { scale, units } => {
            let scale = u32::from(*scale);
            for (r, x) in units.iter_mut().enumerate() {
                if live(r) {
                    let next = arithmetic(i128::from(*x), scale, arith, by)?;
                    if next.abs() >= MAX_DECIMAL_UNITS {
                        return Err(format!("a value leaves the range of a DECIMAL(18,{scale})"));
                    }
                    let next = i64::try_from(next).map_err(|_| "a value overflows".to_string())?;
                    changed += u64::from(next != *x);
                    *x = next;
                }
            }
        }
        Data::Float(v) => {
            let f = by.float();
            for (r, x) in v.iter_mut().enumerate() {
                if live(r) {
                    let next = match arith {
                        Arith::Mul => *x * f,
                        Arith::Add => *x + f,
                        Arith::Sub => *x - f,
                        Arith::Set => f,
                    };
                    if !next.is_finite() {
                        return Err("a value is not a finite number".to_string());
                    }
                    changed += u64::from(next != *x);
                    *x = next;
                }
            }
        }
        other => {
            return Err(format!(
                "{} holds {}; only a column of numbers is scaled or set",
                column.name,
                kind(other)
            ));
        }
    }
    Ok(changed)
}

/// Returns the rows whose value is not what it was.
fn shift_values(column: &mut Drawn, chosen: &[bool], by: i64) -> Result<u64, String> {
    let mut changed = 0u64;
    let nulls = column.nulls.clone();
    let live = |r: usize| chosen[r] && nulls.as_ref().is_none_or(|n| n[r] == 0);
    let (first, last) = (parse_day("0001-01-01")?, parse_day("9999-12-31")?);
    match &mut column.data {
        Data::Day(v) => {
            if by % 86_400 != 0 {
                return Err(format!(
                    "{} holds dates, which move in whole days; shift it by days or weeks",
                    column.name
                ));
            }
            let days = by / 86_400;
            for (r, x) in v.iter_mut().enumerate() {
                if live(r) {
                    let next = i64::from(*x) + days;
                    if !(first..=last).contains(&next) {
                        return Err("a date leaves the years 1 to 9999".to_string());
                    }
                    changed += u64::from(days != 0);
                    *x = i32::try_from(next).map_err(|_| "a date overflows".to_string())?;
                }
            }
        }
        Data::Moment(v) => {
            for (r, x) in v.iter_mut().enumerate() {
                if live(r) {
                    let next = x.checked_add(by).ok_or("a timestamp overflows")?;
                    if !(first * 86_400..(last + 1) * 86_400).contains(&next) {
                        return Err("a timestamp leaves the years 1 to 9999".to_string());
                    }
                    changed += u64::from(by != 0);
                    *x = next;
                }
            }
        }
        other => {
            return Err(format!(
                "{} holds {}; only a date or a timestamp is shifted",
                column.name,
                kind(other)
            ));
        }
    }
    Ok(changed)
}

/// The rows at `rows` of `data`, in that order.
fn take(data: &Data, rows: &[usize]) -> Data {
    fn pick<T: Clone>(v: &[T], rows: &[usize]) -> Vec<T> {
        rows.iter().map(|&r| v[r].clone()).collect()
    }
    match data {
        Data::Ids { values, text } => Data::Ids {
            values: pick(values, rows),
            text: text.clone(),
        },
        Data::Int(v) => Data::Int(pick(v, rows)),
        Data::Decimal { scale, units } => Data::Decimal {
            scale: *scale,
            units: pick(units, rows),
        },
        Data::Float(v) => Data::Float(pick(v, rows)),
        Data::Dict { codes, dict } => Data::Dict {
            codes: pick(codes, rows),
            dict: dict.clone(),
        },
        Data::Pattern { prefix, indexes } => Data::Pattern {
            prefix: prefix.clone(),
            indexes: pick(indexes, rows),
        },
        Data::Flag(v) => Data::Flag(pick(v, rows)),
        Data::Day(v) => Data::Day(pick(v, rows)),
        Data::Moment(v) => Data::Moment(pick(v, rows)),
    }
}

/// Put the rows of `more` after those of `data`; both are the same kind of column.
fn append(data: &mut Data, more: Data) {
    match (data, more) {
        (Data::Ids { values, .. }, Data::Ids { values: m, .. }) => values.extend(m),
        (Data::Int(v), Data::Int(m)) => v.extend(m),
        (Data::Decimal { units, .. }, Data::Decimal { units: m, .. }) => units.extend(m),
        (Data::Float(v), Data::Float(m)) => v.extend(m),
        (Data::Dict { codes, .. }, Data::Dict { codes: m, .. }) => codes.extend(m),
        (Data::Pattern { indexes, .. }, Data::Pattern { indexes: m, .. }) => indexes.extend(m),
        (Data::Flag(v), Data::Flag(m)) => v.extend(m),
        (Data::Day(v), Data::Day(m)) => v.extend(m),
        (Data::Moment(v), Data::Moment(m)) => v.extend(m),
        _ => unreachable!("rows taken from a column are the column's own kind"),
    }
}

fn keep_rows(table: &mut DrawnTable, remove: &[bool]) {
    let kept: Vec<usize> = (0..remove.len()).filter(|&r| !remove[r]).collect();
    for column in &mut table.columns {
        column.data = take(&column.data, &kept);
        if let Some(nulls) = &column.nulls {
            column.nulls = Some(kept.iter().map(|&r| nulls[r]).collect());
        }
    }
    table.rows = kept.len() as u64;
}

/// Mark, in `removed`, every row that refers (through a foreign key, transitively) to a row that
/// is marked; returns the tables that gained rows.
fn cascade(plan: &Plan, twin: &Twin, removed: &mut [Vec<bool>], mut queue: Vec<usize>) {
    while let Some(parent) = queue.pop() {
        for (child, table) in plan.tables.iter().enumerate() {
            for (c, column) in table.columns.iter().enumerate() {
                let Spec::Foreign {
                    table: p,
                    column: k,
                    ..
                } = column.spec
                else {
                    continue;
                };
                if p != parent {
                    continue;
                }
                let Data::Ids { values: keys, .. } = &twin.tables[parent].columns[k].data else {
                    continue;
                };
                let gone: HashSet<i64> = keys
                    .iter()
                    .zip(&removed[parent])
                    .filter(|&(_, &r)| r)
                    .map(|(&v, _)| v)
                    .collect();
                if gone.is_empty() {
                    continue;
                }
                let drawn = &twin.tables[child].columns[c];
                let Data::Ids { values, .. } = &drawn.data else {
                    continue;
                };
                let mut gained = false;
                for (r, v) in values.iter().enumerate() {
                    if !removed[child][r] && !is_null(drawn, r) && gone.contains(v) {
                        removed[child][r] = true;
                        gained = true;
                    }
                }
                if gained {
                    queue.push(child);
                }
            }
        }
    }
}

/// Whether row `x` of the drawing `a` and row `y` of the drawing `b` of one column hold different
/// values (a NULL equals a NULL).
fn differs(a: &Drawn, x: usize, b: &Drawn, y: usize) -> bool {
    let null = |d: &Drawn, r: usize| d.nulls.as_ref().is_some_and(|n| n[r] != 0);
    if null(a, x) || null(b, y) {
        return null(a, x) != null(b, y);
    }
    match (&a.data, &b.data) {
        (Data::Int(p), Data::Int(q)) => p[x] != q[y],
        (Data::Decimal { units: p, .. }, Data::Decimal { units: q, .. }) => p[x] != q[y],
        (Data::Float(p), Data::Float(q)) => p[x] != q[y],
        (Data::Day(p), Data::Day(q)) => p[x] != q[y],
        (Data::Moment(p), Data::Moment(q)) => p[x] != q[y],
        (Data::Dict { codes: p, dict: dp }, Data::Dict { codes: q, dict: dq }) => {
            dp[p[x] as usize] != dq[q[y] as usize]
        }
        _ => false,
    }
}

/// A text as the grammar writes it, so that a quote in it is doubled and the message can be pasted back.
fn quoted(text: &str) -> String {
    format!("'{}'", text.replace('\'', "''"))
}

fn describe_values(dict: &[String]) -> String {
    let shown: Vec<&str> = dict.iter().take(10).map(String::as_str).collect();
    let more = if dict.len() > 10 { ", ..." } else { "" };
    format!("{}{more}", shown.join(", "))
}

/// How many rows break each order the plan keeps, as a message for the first that does.
fn broken_order(plan: &Plan, twin: &Twin) -> Option<String> {
    for order in &plan.orders {
        let table = &twin.tables[order.table];
        let (low, high) = (&table.columns[order.low], &table.columns[order.high]);
        let out = |r: usize| !is_null(low, r) && !is_null(high, r);
        let n = match (&low.data, &high.data) {
            (Data::Day(a), Data::Day(b)) => (0..a.len()).filter(|&r| out(r) && a[r] > b[r]).count(),
            (Data::Moment(a), Data::Moment(b)) => {
                (0..a.len()).filter(|&r| out(r) && a[r] > b[r]).count()
            }
            (Data::Int(a), Data::Int(b)) => (0..a.len()).filter(|&r| out(r) && a[r] > b[r]).count(),
            (Data::Decimal { units: a, .. }, Data::Decimal { units: b, .. }) => {
                (0..a.len()).filter(|&r| out(r) && a[r] > b[r]).count()
            }
            (Data::Float(a), Data::Float(b)) => {
                (0..a.len()).filter(|&r| out(r) && a[r] > b[r]).count()
            }
            _ => 0,
        };
        if n > 0 {
            return Some(format!(
                "{n} rows of {} would have {} after {}, which the data never does; change both, as in \
                 'shift {t}.{h} +N days; shift {t}.{l} +N days'",
                table.name,
                low.name,
                high.name,
                t = table.name,
                l = low.name,
                h = high.name,
            ));
        }
    }
    None
}

/// Apply `statements`, resolved to `targets`, to `twin`, whose plan is `plan`.
pub fn apply(
    plan: &Plan,
    twin: &mut Twin,
    seed: u64,
    statements: &[Statement],
    targets: &[Target],
    limits: &Limits,
) -> Result<Report, String> {
    if statements.len() != targets.len() {
        return Err("each statement needs what it names resolved".to_string());
    }
    let before: Vec<u64> = twin.tables.iter().map(|t| t.rows).collect();
    let mut kept: Vec<(usize, usize, Drawn)> = Vec::new();
    for target in targets {
        let (Some(name), Ok(t)) = (&target.column, table_at(plan, &target.table)) else {
            continue;
        };
        if let Ok(c) = column_at(&twin.tables[t], name)
            && !kept.iter().any(|(kt, kc, _)| (*kt, *kc) == (t, c))
        {
            kept.push((t, c, twin.tables[t].columns[c].clone()));
        }
    }
    // Where each row came from in the drawn twin, and None for a row a statement added.
    let mut origin: Vec<Vec<Option<usize>>> = twin
        .tables
        .iter()
        .map(|t| (0..t.rows as usize).map(Some).collect())
        .collect();
    let mut steps = Vec::new();
    for (n, (statement, target)) in statements.iter().zip(targets).enumerate() {
        let number = n + 1;
        let fail = |e: String| format!("statement {number} ({}): {e}", statement.text);
        let t = table_at(plan, &target.table).map_err(fail)?;
        let stream = Stream::new(seed, "simulate", &format!("{number}:{}", target.table));
        let mut step = Step {
            text: statement.text.clone(),
            table: target.table.clone(),
            column: target.column.clone(),
            matched: 0,
            selected: 0,
            changed: 0,
            dropped: Vec::new(),
            note: None,
        };
        let mask = select(&twin.tables[t], &statement.conditions).map_err(fail)?;
        match &statement.change {
            Change::Scale { .. } | Change::Shift { .. } | Change::Recode { .. } => {
                let name = target.column.as_deref().ok_or_else(|| {
                    fail("it names a table, and the change needs a column".to_string())
                })?;
                let c = column_at(&twin.tables[t], name).map_err(fail)?;
                if plan.is_conserved(t, c) {
                    return Err(fail(format!(
                        "{name} is the total of the rows that refer to its row, so it follows them; \
                         change the column the total is made of"
                    )));
                }
                if matches!(
                    plan.tables[t].columns[c].spec,
                    Spec::Key { .. } | Spec::Foreign { .. }
                ) {
                    return Err(fail(format!(
                        "{name} is a key; changing a key would change what rows refer to what"
                    )));
                }
                let column = &mut twin.tables[t].columns[c];
                let mut live = mask.clone();
                if let Change::Recode { from, .. } = &statement.change {
                    let Data::Dict { codes, dict } = &column.data else {
                        return Err(fail(format!(
                            "{name} holds {}; only a category has its values replaced",
                            kind(&column.data)
                        )));
                    };
                    let at = dict.iter().position(|v| v == from).ok_or_else(|| {
                        fail(format!(
                            "{name} holds no value {}; it holds {}",
                            quoted(from),
                            describe_values(dict)
                        ))
                    })?;
                    for (r, slot) in live.iter_mut().enumerate() {
                        *slot &= codes[r] as usize == at;
                    }
                }
                for (r, slot) in live.iter_mut().enumerate() {
                    *slot &= !is_null(column, r);
                }
                step.matched = counted(&live);
                if step.matched == 0 {
                    return Err(fail(format!(
                        "the condition selects no row of {}",
                        target.table
                    )));
                }
                let picked = chosen(stream, &live, statement.share);
                step.selected = counted(&picked);
                if step.selected == 0 {
                    return Err(fail(format!(
                        "the share selects none of the {} rows that match",
                        step.matched
                    )));
                }
                match &statement.change {
                    Change::Scale { arith, by } => {
                        step.changed = scale_values(column, &picked, *arith, *by).map_err(fail)?;
                    }
                    Change::Shift { by, .. } => {
                        step.changed = shift_values(column, &picked, *by).map_err(fail)?;
                    }
                    Change::Recode { to, .. } => {
                        let Data::Dict { codes, dict } = &mut column.data else {
                            unreachable!("checked above")
                        };
                        let at = match dict.iter().position(|v| v == to) {
                            Some(at) => at,
                            None => {
                                dict.push(to.clone());
                                step.note = Some(format!(
                                    "{} is a value the column did not hold",
                                    quoted(to)
                                ));
                                dict.len() - 1
                            }
                        };
                        for (code, &p) in codes.iter_mut().zip(&picked) {
                            if p {
                                step.changed += u64::from(*code as usize != at);
                                *code = at as u32;
                            }
                        }
                    }
                    _ => unreachable!("a change of values"),
                }
                if step.changed == 0 {
                    let none = "no value changed: the statement leaves what it selects as it was";
                    step.note = Some(match step.note.take() {
                        Some(note) => format!("{note}; {none}"),
                        None => none.to_string(),
                    });
                }
            }
            Change::Drop => {
                step.matched = counted(&mask);
                if step.matched == 0 {
                    return Err(fail(format!(
                        "the condition selects no row of {}",
                        target.table
                    )));
                }
                let picked = chosen(stream, &mask, statement.share);
                step.selected = counted(&picked);
                step.changed = step.selected;
                if step.changed == 0 {
                    return Err(fail(format!(
                        "the share selects none of the {} rows that match",
                        step.matched
                    )));
                }
                let mut removed: Vec<Vec<bool>> = twin
                    .tables
                    .iter()
                    .map(|table| vec![false; table.rows as usize])
                    .collect();
                removed[t] = picked;
                cascade(plan, twin, &mut removed, vec![t]);
                for (i, gone) in removed.iter().enumerate() {
                    let n = counted(gone);
                    if n > 0 {
                        step.dropped.push((plan.tables[i].name.clone(), n));
                        keep_rows(&mut twin.tables[i], gone);
                        let mut flags = gone.iter();
                        origin[i].retain(|_| flags.next() == Some(&false));
                    }
                }
            }
            Change::Grow => {
                if plan.conserves.iter().any(|c| c.parent.0 == t) {
                    return Err(fail(format!(
                        "{} holds a total of the rows that refer to it, which a row with none would not \
                         have; add rows to the table the total is made of",
                        target.table
                    )));
                }
                step.matched = counted(&mask);
                if step.matched == 0 {
                    return Err(fail(format!(
                        "the condition selects no row of {}",
                        target.table
                    )));
                }
                let wanted = count_of(step.matched as usize, statement.share);
                if wanted == 0 {
                    return Err(fail(format!(
                        "the share gives no row out of the {} that match",
                        step.matched
                    )));
                }
                let held: u128 = twin.tables.iter().map(|x| u128::from(x.rows)).sum();
                let cells: u128 = twin
                    .tables
                    .iter()
                    .map(|x| u128::from(x.rows) * x.columns.len() as u128)
                    .sum();
                let columns = twin.tables[t].columns.len() as u128;
                if wanted > MAX_ADDED
                    || u128::from(twin.tables[t].rows) + wanted > u128::from(MAX_ROWS)
                    || held + wanted > u128::from(limits.rows)
                    || cells + wanted * columns > u128::from(limits.cells)
                {
                    return Err(fail(format!(
                        "adding {wanted} rows is more than a simulation may have: the twin holds {held} \
                         rows and {cells} values, and at most {} rows and {} values are held",
                        limits.rows, limits.cells
                    )));
                }
                for column in &plan.tables[t].columns {
                    if column.unique && !matches!(column.spec, Spec::Key { .. }) {
                        return Err(fail(format!(
                            "{} is unique and not a key, so a copy of a row cannot be added",
                            column.name
                        )));
                    }
                }
                let order = hashed(stream, &mask);
                let sources: Vec<usize> = (0..wanted as usize)
                    .map(|j| order[j % order.len()])
                    .collect();
                let rows = twin.tables[t].rows;
                for (c, column) in twin.tables[t].columns.iter_mut().enumerate() {
                    let mut more = take(&column.data, &sources);
                    if matches!(plan.tables[t].columns[c].spec, Spec::Key { .. }) {
                        let Data::Ids { values, .. } = &column.data else {
                            return Err(fail(format!("{} is not drawn as keys", column.name)));
                        };
                        let top = values.iter().copied().max().unwrap_or(0);
                        if let Data::Ids { values: new, .. } = &mut more {
                            for (j, slot) in new.iter_mut().enumerate() {
                                *slot = top + 1 + j as i64;
                            }
                        }
                    }
                    append(&mut column.data, more);
                    if let Some(nulls) = &mut column.nulls {
                        let copied: Vec<u8> = sources.iter().map(|&r| nulls[r]).collect();
                        nulls.extend(copied);
                    }
                }
                twin.tables[t].rows = rows + wanted as u64;
                origin[t].extend(std::iter::repeat_n(None, wanted as usize));
                step.selected = wanted as u64;
                step.changed = wanted as u64;
            }
        }
        steps.push(step);
    }
    if !plan.conserves.is_empty() {
        apply_conserves(plan, twin)?;
    }
    if let Some(message) = broken_order(plan, twin) {
        return Err(message);
    }
    let tables = twin
        .tables
        .iter()
        .zip(&before)
        .filter(|&(t, &b)| t.rows != b)
        .map(|(t, &b)| (t.name.clone(), b, t.rows))
        .collect();
    let net = kept
        .iter()
        .map(|(t, c, was)| {
            let now = &twin.tables[*t].columns[*c];
            let rows = origin[*t]
                .iter()
                .enumerate()
                .filter(|&(r, o)| o.is_some_and(|o| differs(was, o, now, r)))
                .count() as u64;
            (plan.tables[*t].name.clone(), was.name.clone(), rows)
        })
        .collect();
    Ok(Report { steps, tables, net })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::simulate::grammar::parse;
    use crate::twin::generate::{
        generate,
        tests::{ones, shop},
    };

    fn run(
        plan: &Plan,
        twin: &mut Twin,
        text: &str,
        targets: &[(&str, Option<&str>)],
    ) -> Result<Report, String> {
        let statements = parse(text)?;
        let targets: Vec<Target> = targets
            .iter()
            .map(|(t, c)| Target {
                table: (*t).to_string(),
                column: c.map(str::to_string),
            })
            .collect();
        apply(plan, twin, 5, &statements, &targets, &Limits::none())
    }

    fn drawn() -> (Plan, Twin) {
        let plan = shop(200, 2_000);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        (plan, twin)
    }

    fn units(twin: &Twin, table: usize, column: usize) -> Vec<i64> {
        match &twin.tables[table].columns[column].data {
            Data::Decimal { units, .. } => units.clone(),
            other => panic!("{other:?}"),
        }
    }

    fn codes(twin: &Twin) -> Vec<u32> {
        match &twin.tables[0].columns[1].data {
            Data::Dict { codes, .. } => codes.clone(),
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn a_factor_is_applied_to_each_value_exactly_and_to_no_other() {
        let (plan, mut twin) = drawn();
        let before = units(&twin, 1, 4);
        let report = run(
            &plan,
            &mut twin,
            "s.orders.total *= 1.05",
            &[("s.orders", Some("total"))],
        )
        .unwrap();
        let after = units(&twin, 1, 4);
        assert_eq!(report.steps[0].changed, 2_000);
        for (b, a) in before.iter().zip(&after) {
            assert_eq!(*a as i128, round_div(*b as i128 * 105, 100));
        }
    }

    #[test]
    fn a_condition_limits_the_change_to_the_rows_it_selects() {
        let (plan, mut twin) = drawn();
        let before = units(&twin, 1, 4);
        let report = run(
            &plan,
            &mut twin,
            "s.orders.total += 1.50 where total > 40",
            &[("s.orders", Some("total"))],
        )
        .unwrap();
        let after = units(&twin, 1, 4);
        let mut touched = 0;
        for (b, a) in before.iter().zip(&after) {
            if *b > 4_000 {
                assert_eq!(*a, *b + 150);
                touched += 1;
            } else {
                assert_eq!(a, b);
            }
        }
        assert_eq!(report.steps[0].matched, touched);
    }

    #[test]
    fn a_number_with_more_decimals_than_the_column_is_refused() {
        let (plan, mut twin) = drawn();
        let error = run(
            &plan,
            &mut twin,
            "s.orders.total += 0.005",
            &[("s.orders", Some("total"))],
        )
        .unwrap_err();
        assert!(error.contains("decimals"), "{error}");
    }

    #[test]
    fn churn_takes_the_children_with_it_and_a_share_is_the_nearest_whole_number() {
        let (plan, mut twin) = drawn();
        let trade = {
            let c = codes(&twin);
            c.iter().filter(|&&x| x == 1).count()
        };
        let report = run(
            &plan,
            &mut twin,
            "drop 10% of s.customers where segment = 'trade'",
            &[("s.customers", None)],
        )
        .unwrap();
        let step = &report.steps[0];
        assert_eq!(step.matched as usize, trade);
        assert_eq!(step.changed as usize, (trade as f64 * 0.1).round() as usize);
        assert_eq!(twin.tables[0].rows, 200 - step.changed);
        assert!(step.dropped.iter().any(|(t, n)| t == "s.orders" && *n > 0));
        let Data::Ids {
            values: parents, ..
        } = &twin.tables[0].columns[0].data
        else {
            panic!()
        };
        let parents: HashSet<i64> = parents.iter().copied().collect();
        let Data::Ids { values: fks, .. } = &twin.tables[1].columns[1].data else {
            panic!()
        };
        assert!(fks.iter().all(|k| parents.contains(k)));
        assert_eq!(twin.tables[1].rows as usize, fks.len());
        assert_eq!(units(&twin, 1, 4).len(), fks.len());
    }

    #[test]
    fn the_same_seed_takes_the_same_rows() {
        let (plan, twin) = drawn();
        let mut a = twin.clone();
        let mut b = twin.clone();
        let text = "drop 10% of s.customers";
        run(&plan, &mut a, text, &[("s.customers", None)]).unwrap();
        run(&plan, &mut b, text, &[("s.customers", None)]).unwrap();
        assert_eq!(a, b);
        let statements = parse(text).unwrap();
        let other = [Target {
            table: "s.customers".into(),
            column: None,
        }];
        let mut c = twin.clone();
        apply(&plan, &mut c, 6, &statements, &other, &Limits::none()).unwrap();
        assert_ne!(a, c);
    }

    #[test]
    fn a_mix_shift_recodes_the_share_asked_of_the_value() {
        let (plan, mut twin) = drawn();
        let retail = codes(&twin).iter().filter(|&&x| x == 0).count();
        let report = run(
            &plan,
            &mut twin,
            "s.customers.segment: 'retail' -> 'trade' for 30%",
            &[("s.customers", Some("segment"))],
        )
        .unwrap();
        assert_eq!(
            report.steps[0].changed as usize,
            (retail as f64 * 0.3).round() as usize
        );
        assert_eq!(
            codes(&twin).iter().filter(|&&x| x == 0).count(),
            retail - report.steps[0].changed as usize
        );
    }

    #[test]
    fn a_value_the_column_never_held_is_added_to_it_and_said() {
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "s.customers.segment: 'retail' -> 'partner' for 10%",
            &[("s.customers", Some("segment"))],
        )
        .unwrap();
        assert!(report.steps[0].note.as_ref().unwrap().contains("partner"));
        assert!(codes(&twin).contains(&2));
    }

    #[test]
    fn a_shift_moves_a_timestamp_and_a_date_order_it_breaks_is_refused() {
        let (plan, mut twin) = drawn();
        let error = run(
            &plan,
            &mut twin,
            "shift s.orders.placed +7 days",
            &[("s.orders", Some("placed"))],
        )
        .unwrap_err();
        assert!(error.contains("after"), "{error}");
        let (plan, mut twin) = drawn();
        let Data::Moment(before) = twin.tables[1].columns[2].data.clone() else {
            panic!()
        };
        run(
            &plan,
            &mut twin,
            "shift s.orders.placed +7 days; shift s.orders.shipped +7 days",
            &[("s.orders", Some("placed")), ("s.orders", Some("shipped"))],
        )
        .unwrap();
        let Data::Moment(after) = &twin.tables[1].columns[2].data else {
            panic!()
        };
        assert!(before.iter().zip(after).all(|(b, a)| *a == b + 7 * 86_400));
    }

    #[test]
    fn statements_that_undo_each_other_leave_no_net_change() {
        let (plan, mut twin) = drawn();
        let t = ("s.orders", Some("total"));
        let report = run(
            &plan,
            &mut twin,
            "s.orders.total *= 2; s.orders.total *= 0.5",
            &[t, t],
        )
        .unwrap();
        assert!(report.steps.iter().all(|s| s.changed > 0));
        assert_eq!(
            report.net,
            vec![("s.orders".to_string(), "total".to_string(), 0)]
        );
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "s.orders.total += 1; s.orders.total -= 1",
            &[t, t],
        )
        .unwrap();
        assert_eq!(report.net[0].2, 0);
        let (plan, mut twin) = drawn();
        let report = run(&plan, &mut twin, "s.orders.total += 1", &[t]).unwrap();
        assert_eq!(report.net[0].2, 2_000);
    }

    #[test]
    fn rows_added_or_taken_out_are_not_changes_of_value_and_what_stays_is_compared_where_it_was() {
        let (plan, mut twin) = drawn();
        let t = ("s.orders", Some("total"));
        let none = ("s.orders", None);
        let report = run(
            &plan,
            &mut twin,
            "add 10% rows to s.orders like total > 40; s.orders.total *= 2; s.orders.total *= 0.5",
            &[none, t, t],
        )
        .unwrap();
        assert!(twin.tables[1].rows > 2_000);
        assert_eq!(report.net[0].2, 0);
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "drop 50% of s.orders where total > 40; s.orders.total += 1; s.orders.total -= 1",
            &[none, t, t],
        )
        .unwrap();
        assert!(twin.tables[1].rows < 2_000);
        assert_eq!(report.net[0].2, 0);
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "drop 50% of s.orders where total > 40; s.orders.total += 1",
            &[none, t],
        )
        .unwrap();
        assert_eq!(report.net[0].2, twin.tables[1].rows);
    }

    #[test]
    fn a_quote_in_a_value_is_doubled_in_what_is_said_of_it() {
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "s.customers.segment: 'retail' -> 'it''s' for 50%",
            &[("s.customers", Some("segment"))],
        )
        .unwrap();
        assert_eq!(
            report.steps[0].note.as_deref(),
            Some("'it''s' is a value the column did not hold")
        );
        let error = run(
            &plan,
            &mut twin,
            "s.customers.segment: 'o''k' -> 'trade' for 50%",
            &[("s.customers", Some("segment"))],
        )
        .unwrap_err();
        assert!(error.contains("no value 'o''k'"), "{error}");
    }

    #[test]
    fn growth_adds_copies_with_new_keys() {
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "add 20% rows to s.orders like total > 40",
            &[("s.orders", None)],
        )
        .unwrap();
        let added = report.steps[0].changed;
        assert_eq!(added, (report.steps[0].matched as f64 * 0.2).round() as u64);
        assert_eq!(twin.tables[1].rows, 2_000 + added);
        let Data::Ids { values, .. } = &twin.tables[1].columns[0].data else {
            panic!()
        };
        let unique: HashSet<i64> = values.iter().copied().collect();
        assert_eq!(unique.len(), values.len());
        assert!(units(&twin, 1, 4)[2_000..].iter().all(|&u| u > 4_000));
    }

    #[test]
    fn changed_counts_the_values_that_differ_and_selected_the_rows_chosen() {
        let (plan, mut twin) = drawn();
        let nonzero = units(&twin, 1, 4).iter().filter(|&&u| u != 0).count() as u64;
        let report = run(
            &plan,
            &mut twin,
            "s.orders.total *= 2",
            &[("s.orders", Some("total"))],
        )
        .unwrap();
        assert_eq!(report.steps[0].selected, 2_000);
        assert_eq!(report.steps[0].changed, nonzero);
        let (plan, mut twin) = drawn();
        let report = run(
            &plan,
            &mut twin,
            "s.orders.total *= 1",
            &[("s.orders", Some("total"))],
        )
        .unwrap();
        assert_eq!(report.steps[0].selected, 2_000);
        assert_eq!(report.steps[0].changed, 0);
        assert!(
            report.steps[0]
                .note
                .as_deref()
                .unwrap()
                .contains("no value")
        );
    }

    #[test]
    fn growth_past_the_limits_is_refused_before_any_row_is_made() {
        let (plan, mut twin) = drawn();
        let before = twin.tables[1].rows;
        let limits = Limits {
            rows: 2_200 + 200,
            cells: u64::MAX,
        };
        let statements = parse("add 50% rows to s.orders").unwrap();
        let targets = [Target {
            table: "s.orders".to_string(),
            column: None,
        }];
        let error = apply(&plan, &mut twin, 5, &statements, &targets, &limits).unwrap_err();
        assert!(error.contains("more than a simulation"), "{error}");
        assert_eq!(twin.tables[1].rows, before);
        let limits = Limits {
            rows: u64::MAX,
            cells: 1_000,
        };
        let error = apply(&plan, &mut twin, 5, &statements, &targets, &limits).unwrap_err();
        assert!(error.contains("more than a simulation"), "{error}");
    }

    #[test]
    fn several_statements_that_grow_a_table_are_held_to_the_limits_together() {
        let (plan, mut twin) = drawn();
        let limits = Limits {
            rows: 2_200 + 1_500,
            cells: u64::MAX,
        };
        let statements = parse("add 50% rows to s.orders; add 50% rows to s.orders").unwrap();
        let targets = [
            Target {
                table: "s.orders".to_string(),
                column: None,
            },
            Target {
                table: "s.orders".to_string(),
                column: None,
            },
        ];
        assert!(apply(&plan, &mut twin, 5, &statements, &targets, &limits).is_err());
    }

    #[test]
    fn what_cannot_be_applied_exactly_is_refused_with_a_reason() {
        let (plan, mut twin) = drawn();
        type Case<'a> = (&'a str, (&'a str, Option<&'a str>), &'a str);
        let cases: [Case; 6] = [
            (
                "s.orders.total *= 2 where total > 1000000",
                ("s.orders", Some("total")),
                "no row",
            ),
            ("s.customers.id *= 2", ("s.customers", Some("id")), "key"),
            (
                "s.orders.customer_id += 1",
                ("s.orders", Some("customer_id")),
                "key",
            ),
            (
                "s.customers.segment *= 2",
                ("s.customers", Some("segment")),
                "category",
            ),
            (
                "s.orders.total *= 2 where nothing = 1",
                ("s.orders", Some("total")),
                "no column",
            ),
            (
                "s.customers.segment: 'gone' -> 'x'",
                ("s.customers", Some("segment")),
                "no value",
            ),
        ];
        for (text, target, reason) in cases {
            let error = run(&plan, &mut twin.clone(), text, &[target]).unwrap_err();
            assert!(error.contains(reason), "{text}: {error}");
        }
        let _ = &mut twin;
    }

    #[test]
    fn a_total_the_plan_keeps_follows_its_children() {
        let plan = Plan::from_json(
            r#"{"seed":3,"start":"2024-01-01","days":100,"tables":[
              {"name":"s.orders","rows":50,"columns":[
                {"name":"id","kind":"key"},
                {"name":"total","kind":"measure","type":"decimal","scale":2,"mean":10,"sigma":0.1}]},
              {"name":"s.items","rows":200,"columns":[
                {"name":"id","kind":"key"},
                {"name":"order_id","kind":"foreign_key","references":{"table":"s.orders","column":"id"}},
                {"name":"price","kind":"measure","type":"decimal","scale":2,"mean":5,"sigma":0.1}]}],
              "conserves":[{"parent":["s.orders","total"],"child_key":["s.items","order_id"],"child_value":["s.items","price"],"factor":1.0}]}"#,
        )
        .unwrap();
        let mut twin = generate(&plan, &vec![1.0; plan.params().len()], 1.0).unwrap();
        let total = |t: &Twin| units(t, 0, 1).iter().sum::<i64>();
        let items = |t: &Twin| units(t, 1, 2).iter().sum::<i64>();
        assert_eq!(total(&twin), items(&twin));
        run(
            &plan,
            &mut twin,
            "s.items.price *= 2",
            &[("s.items", Some("price"))],
        )
        .unwrap();
        assert_eq!(total(&twin), items(&twin));
        run(
            &plan,
            &mut twin,
            "drop 20% of s.orders",
            &[("s.orders", None)],
        )
        .unwrap();
        assert_eq!(total(&twin), items(&twin));
        let error = run(
            &plan,
            &mut twin,
            "s.orders.total *= 2",
            &[("s.orders", Some("total"))],
        )
        .unwrap_err();
        assert!(error.contains("total of"), "{error}");
        let error = run(
            &plan,
            &mut twin,
            "add 10% rows to s.orders",
            &[("s.orders", None)],
        )
        .unwrap_err();
        assert!(error.contains("total of"), "{error}");
    }
}

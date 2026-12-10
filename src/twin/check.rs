//! Checking a drawn twin against its plan: keys unique, foreign keys resolving, values inside
//! their declared sets and ranges, orderings and conserved totals holding.
//!
//! The checks read the drawn columns, not the plan's intent, so a bug in the generator shows
//! here instead of passing because both sides assume the same thing.

use super::generate::{Data, Drawn, Twin};
use super::plan::{Plan, Spec};

#[derive(Clone, Debug, PartialEq)]
pub struct Check {
    /// `unique`, `not_null`, `foreign_key`, `accepted_values`, `range`, `ordering` or `conserves`.
    pub kind: &'static str,
    /// The relation (table) and, when the check is about one, the column.
    pub table: String,
    pub column: Option<String>,
    pub detail: String,
    /// Rows that break the check.
    pub violations: u64,
}

impl Check {
    pub fn holds(&self) -> bool {
        self.violations == 0
    }
}

/// Every check the plan asks for, run on `twin`.
pub fn check(plan: &Plan, twin: &Twin) -> Vec<Check> {
    let mut found = Vec::new();
    for (t, table) in plan.tables.iter().enumerate() {
        let drawn = &twin.tables[t];
        found.push(Check {
            kind: "row_count",
            table: table.name.clone(),
            column: None,
            detail: format!("{} rows", drawn.rows),
            violations: u64::from(drawn.rows == 0),
        });
        for (c, column) in table.columns.iter().enumerate() {
            let data = &drawn.columns[c];
            let here = |kind: &'static str, detail: String, violations: u64| Check {
                kind,
                table: table.name.clone(),
                column: Some(column.name.clone()),
                detail,
                violations,
            };
            if column.unique {
                found.push(here(
                    "unique",
                    "no value repeats".to_string(),
                    repeats(data),
                ));
            }
            if column.nulls == 0.0 {
                let nulls = data
                    .nulls
                    .as_ref()
                    .map_or(0, |n| n.iter().filter(|&&x| x != 0).count() as u64);
                found.push(here("not_null", "no row is NULL".to_string(), nulls));
            }
            match &column.spec {
                Spec::Foreign {
                    table: p,
                    column: k,
                    cover,
                    ..
                } => {
                    let parent = &twin.tables[*p].columns[*k];
                    let target = format!(
                        "{}.{}",
                        plan.tables[*p].name, plan.tables[*p].columns[*k].name
                    );
                    // Fewer rows than parents cannot cover them all, and that conflict is reported
                    // as a violation rather than left out.
                    if *cover {
                        found.push(here(
                            "cover",
                            format!("every row of {target} has a row here"),
                            childless(data, parent),
                        ));
                    }
                    found.push(here(
                        "foreign_key",
                        format!("every value is in {target}"),
                        orphans(data, parent),
                    ));
                }
                Spec::Category { values, .. } => {
                    let outside = match &data.data {
                        Data::Dict { codes, dict } => {
                            let known: Vec<bool> = dict
                                .iter()
                                .map(|d| values.iter().any(|(v, _)| v == d))
                                .collect();
                            codes
                                .iter()
                                .enumerate()
                                .filter(|(i, c)| {
                                    live(data, *i)
                                        && !known.get(**c as usize).copied().unwrap_or(false)
                                })
                                .count() as u64
                        }
                        _ => 1,
                    };
                    let names: Vec<&str> = values.iter().map(|(v, _)| v.as_str()).collect();
                    found.push(here(
                        "accepted_values",
                        format!("one of {}", names.join(", ")),
                        outside,
                    ));
                }
                Spec::Measure(measure)
                    if measure.hard_min.is_some() || measure.hard_max.is_some() =>
                {
                    let (lo, hi) = (
                        measure.hard_min.unwrap_or(f64::NEG_INFINITY),
                        measure.hard_max.unwrap_or(f64::INFINITY),
                    );
                    let outside = outside_range(data, lo, hi);
                    found.push(here(
                        "range",
                        format!("between {} and {}", show(lo), show(hi)),
                        outside,
                    ));
                }
                _ => {}
            }
        }
    }
    for order in &plan.orders {
        let table = &plan.tables[order.table];
        let drawn = &twin.tables[order.table];
        let broken = out_of_order(&drawn.columns[order.low], &drawn.columns[order.high]);
        found.push(Check {
            kind: "ordering",
            table: table.name.clone(),
            column: Some(table.columns[order.high].name.clone()),
            detail: format!(
                "{} <= {}",
                table.columns[order.low].name, table.columns[order.high].name
            ),
            violations: broken,
        });
    }
    for conserve in &plan.conserves {
        found.push(conserved(plan, twin, conserve));
    }
    found
}

fn show(bound: f64) -> String {
    if bound.is_finite() {
        format!("{bound}")
    } else {
        "unbounded".to_string()
    }
}

fn live(column: &Drawn, row: usize) -> bool {
    column.nulls.as_ref().is_none_or(|n| n[row] == 0)
}

/// Rows whose non-NULL value appeared before.
fn repeats(column: &Drawn) -> u64 {
    match &column.data {
        Data::Ids { values, .. } | Data::Int(values) | Data::Moment(values) => {
            repeated(values, column)
        }
        Data::Day(values) => repeated(
            &values.iter().map(|&v| i64::from(v)).collect::<Vec<_>>(),
            column,
        ),
        Data::Decimal { units, .. } => repeated(units, column),
        Data::Pattern { indexes, .. } => repeated(
            &indexes.iter().map(|&v| i64::from(v)).collect::<Vec<_>>(),
            column,
        ),
        Data::Dict { codes, .. } => repeated(
            &codes.iter().map(|&v| i64::from(v)).collect::<Vec<_>>(),
            column,
        ),
        Data::Float(values) => repeated(
            &values
                .iter()
                .map(|v| v.to_bits() as i64)
                .collect::<Vec<_>>(),
            column,
        ),
        Data::Flag(_) => u64::MAX,
    }
}

fn repeated(values: &[i64], column: &Drawn) -> u64 {
    let rows: Vec<i64> = values
        .iter()
        .enumerate()
        .filter(|(i, _)| live(column, *i))
        .map(|(_, &v)| v)
        .collect();
    let (Some(&lo), Some(&hi)) = (rows.iter().min(), rows.iter().max()) else {
        return 0;
    };
    let span = (i128::from(hi) - i128::from(lo)) as u128 + 1;
    if span <= 4 * rows.len() as u128 + 64 {
        // A dense range: one bit per possible value.
        let mut seen = vec![0u64; (span as usize).div_ceil(64)];
        let mut again = 0;
        for &v in &rows {
            let at = (i128::from(v) - i128::from(lo)) as usize;
            let (word, bit) = (at / 64, at % 64);
            if seen[word] >> bit & 1 == 1 {
                again += 1;
            } else {
                seen[word] |= 1 << bit;
            }
        }
        again
    } else {
        let mut sorted = rows;
        sorted.sort_unstable();
        sorted.windows(2).filter(|w| w[0] == w[1]).count() as u64
    }
}

/// Rows of `child` whose value is not a value of `parent`.
fn orphans(child: &Drawn, parent: &Drawn) -> u64 {
    let (Data::Ids { values: c, .. }, Data::Ids { values: p, .. }) = (&child.data, &parent.data)
    else {
        return child_rows(child);
    };
    let (Some(&lo), Some(&hi)) = (p.iter().min(), p.iter().max()) else {
        return child_rows(child);
    };
    let span = (i128::from(hi) - i128::from(lo)) as u128 + 1;
    let mut present = vec![false; usize::try_from(span).unwrap_or(0).min(1 << 33)];
    if present.len() as u128 != span {
        return child_rows(child);
    }
    for &v in p {
        present[(i128::from(v) - i128::from(lo)) as usize] = true;
    }
    c.iter()
        .enumerate()
        .filter(|(i, v)| {
            live(child, *i)
                && (i128::from(**v) < i128::from(lo)
                    || i128::from(**v) > i128::from(hi)
                    || !present[(i128::from(**v) - i128::from(lo)) as usize])
        })
        .count() as u64
}

/// Rows of `parent` that no row of `child` refers to.
fn childless(child: &Drawn, parent: &Drawn) -> u64 {
    let (Data::Ids { values: c, .. }, Data::Ids { values: p, .. }) = (&child.data, &parent.data)
    else {
        return 1;
    };
    let mut referred: Vec<i64> = c
        .iter()
        .enumerate()
        .filter(|(i, _)| live(child, *i))
        .map(|(_, v)| *v)
        .collect();
    referred.sort_unstable();
    referred.dedup();
    p.iter()
        .filter(|v| referred.binary_search(v).is_err())
        .count() as u64
}

fn child_rows(column: &Drawn) -> u64 {
    match &column.data {
        Data::Ids { values, .. } => values.len() as u64,
        _ => 1,
    }
}

fn outside_range(column: &Drawn, lo: f64, hi: f64) -> u64 {
    let outside = |i: usize, v: f64| live(column, i) && (v < lo - 1e-9 || v > hi + 1e-9);
    match &column.data {
        Data::Int(values) => values
            .iter()
            .enumerate()
            .filter(|(i, v)| outside(*i, **v as f64))
            .count() as u64,
        Data::Decimal { scale, units } => {
            let factor = 10f64.powi(i32::from(*scale));
            units
                .iter()
                .enumerate()
                .filter(|(i, v)| outside(*i, **v as f64 / factor))
                .count() as u64
        }
        Data::Float(values) => values
            .iter()
            .enumerate()
            .filter(|(i, v)| outside(*i, **v))
            .count() as u64,
        _ => 0,
    }
}

fn out_of_order(low: &Drawn, high: &Drawn) -> u64 {
    fn count<T: PartialOrd>(a: &[T], b: &[T], low: &Drawn, high: &Drawn) -> u64 {
        a.iter()
            .zip(b)
            .enumerate()
            .filter(|(i, (x, y))| live(low, *i) && live(high, *i) && x > y)
            .count() as u64
    }
    match (&low.data, &high.data) {
        (Data::Day(a), Data::Day(b)) => count(a, b, low, high),
        (Data::Moment(a), Data::Moment(b)) | (Data::Int(a), Data::Int(b)) => count(a, b, low, high),
        (Data::Decimal { units: a, .. }, Data::Decimal { units: b, .. }) => count(a, b, low, high),
        (Data::Float(a), Data::Float(b)) => count(a, b, low, high),
        _ => 1,
    }
}

fn conserved(plan: &Plan, twin: &Twin, conserve: &super::plan::Conserve) -> Check {
    let (pt, pc) = conserve.parent;
    let (kt, kc) = conserve.child_key;
    let (_, vc) = conserve.child_value;
    let name =
        |t: usize, c: usize| format!("{}.{}", plan.tables[t].name, plan.tables[t].columns[c].name);
    let detail = format!(
        "{} = {} * sum({}) per {}",
        name(pt, pc),
        conserve.factor,
        name(kt, vc),
        name(kt, kc)
    );
    let broken = (|| {
        let Spec::Foreign {
            column: parent_key, ..
        } = plan.tables[kt].columns[kc].spec
        else {
            return None;
        };
        let Spec::Key { start, .. } = plan.tables[pt].columns[parent_key].spec else {
            return None;
        };
        let Data::Ids { values: keys, .. } = &twin.tables[kt].columns[kc].data else {
            return None;
        };
        let rows = twin.tables[pt].rows as usize;
        let child = &twin.tables[kt].columns[vc];
        let amount = |data: &Data, i: usize| -> Option<f64> {
            match data {
                Data::Int(v) => Some(v[i] as f64),
                Data::Decimal { scale, units } => {
                    Some(units[i] as f64 / 10f64.powi(i32::from(*scale)))
                }
                Data::Float(v) => Some(v[i]),
                _ => None,
            }
        };
        let mut sums = vec![0.0f64; rows];
        for (i, &k) in keys.iter().enumerate() {
            if live(&twin.tables[kt].columns[kc], i) && live(child, i) {
                sums[(k - start) as usize] += amount(&child.data, i)?;
            }
        }
        let parent = &twin.tables[pt].columns[pc];
        let mut broken = 0u64;
        for (i, sum) in sums.iter().enumerate() {
            let held = amount(&parent.data, i)?;
            let wanted = (sum * conserve.factor).max(0.0);
            let tolerance = match &parent.data {
                Data::Decimal { scale, .. } => 0.5 / 10f64.powi(i32::from(*scale)) + 1e-9,
                Data::Int(_) => 0.5 + 1e-9,
                _ => 1e-9 * wanted.abs().max(1.0),
            };
            if (held - wanted).abs() > tolerance {
                broken += 1;
            }
        }
        Some(broken)
    })();
    Check {
        kind: "conserves",
        table: plan.tables[pt].name.clone(),
        column: Some(plan.tables[pt].columns[pc].name.clone()),
        detail,
        violations: broken.unwrap_or(1),
    }
}

#[cfg(test)]
mod tests {
    use super::super::generate::{
        generate,
        tests::{ones, shop},
    };
    use super::*;

    fn covering(customers: u64, orders: u64) -> Plan {
        Plan::from_json(&format!(
            r#"{{"seed":3,"start":"2024-01-01","days":30,"tables":[
              {{"name":"s.customers","rows":{customers},"columns":[{{"name":"id","kind":"key"}}]}},
              {{"name":"s.orders","rows":{orders},"columns":[
                {{"name":"id","kind":"key"}},
                {{"name":"customer_id","kind":"foreign_key","skew":1.6,"cover":true,
                  "references":{{"table":"s.customers","column":"id"}}}}]}}]}}"#
        ))
        .unwrap()
    }

    #[test]
    fn fewer_children_than_parents_is_a_broken_cover_not_a_silent_one() {
        let plan = covering(200, 50);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let cover = check(&plan, &twin)
            .into_iter()
            .find(|c| c.kind == "cover")
            .expect("the cover check is made whatever the sizes");
        assert!(cover.violations >= 150, "{}", cover.violations);
        let plan = covering(50, 200);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let cover = check(&plan, &twin)
            .into_iter()
            .find(|c| c.kind == "cover")
            .unwrap();
        assert_eq!(cover.violations, 0);
    }

    #[test]
    fn a_generated_twin_passes_every_check() {
        let plan = shop(300, 900);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let checks = check(&plan, &twin);
        assert!(checks.iter().any(|c| c.kind == "unique"));
        assert!(checks.iter().any(|c| c.kind == "foreign_key"));
        assert!(checks.iter().any(|c| c.kind == "ordering"));
        assert!(checks.iter().any(|c| c.kind == "range"));
        let broken: Vec<_> = checks.iter().filter(|c| !c.holds()).collect();
        assert!(broken.is_empty(), "{broken:?}");
    }

    #[test]
    fn a_repeated_key_an_orphan_and_a_null_are_found() {
        let plan = shop(100, 300);
        let mut twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        if let Data::Ids { values, .. } = &mut twin.tables[0].columns[0].data {
            values[5] = values[4];
        }
        if let Data::Ids { values, .. } = &mut twin.tables[1].columns[1].data {
            values[0] = 9_999;
        }
        twin.tables[1].columns[0].nulls = Some({
            let mut n = vec![0u8; 300];
            n[3] = 1;
            n
        });
        let checks = check(&plan, &twin);
        let find = |kind: &str, table: &str, column: &str| {
            checks
                .iter()
                .find(|c| c.kind == kind && c.table == table && c.column.as_deref() == Some(column))
                .unwrap()
        };
        assert_eq!(find("unique", "s.customers", "id").violations, 1);
        // The orphan, and every order of the customer whose key the repeat displaced.
        assert!(find("foreign_key", "s.orders", "customer_id").violations >= 2);
        assert_eq!(find("not_null", "s.orders", "id").violations, 1);
    }

    #[test]
    fn a_value_outside_a_range_or_an_order_is_found() {
        let plan = shop(10, 100);
        let mut twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        if let Data::Decimal { units, .. } = &mut twin.tables[1].columns[4].data {
            units[7] = -5;
        }
        if let (Data::Moment(low), Data::Moment(high)) = {
            let (a, b) = twin.tables[1].columns.split_at_mut(3);
            (&mut a[2].data, &mut b[0].data)
        } {
            low[1] = high[1] + 10;
        }
        let checks = check(&plan, &twin);
        assert_eq!(
            checks
                .iter()
                .find(|c| c.kind == "range")
                .unwrap()
                .violations,
            1
        );
        assert_eq!(
            checks
                .iter()
                .find(|c| c.kind == "ordering")
                .unwrap()
                .violations,
            1
        );
    }

    #[test]
    fn a_dense_check_and_a_sparse_check_agree_on_repeats() {
        let column = |values: Vec<i64>| Drawn {
            name: "x".into(),
            data: Data::Int(values),
            nulls: None,
        };
        assert_eq!(repeats(&column(vec![1, 2, 3, 2, 3, 3])), 3);
        assert_eq!(
            repeats(&column(vec![10, 1_000_000_000_000, 7, 1_000_000_000_000])),
            1
        );
        assert_eq!(repeats(&column(vec![])), 0);
    }

    proptest::proptest! {
        /// Whatever the sizes, the seed and the parameters, keys are unique, every foreign key
        /// resolves and a draw is the same when it is made again.
        #[test]
        fn a_draw_keeps_its_keys_and_is_repeatable(
            customers in 1u64..400,
            orders in 1u64..900,
            seed in proptest::prelude::any::<u64>(),
            tilt in 0.2f64..5.0,
        ) {
            let mut plan = shop(customers, orders);
            plan.seed = seed;
            let mut theta = ones(&plan);
            let last = theta.len() - 1;
            theta[last] = tilt;
            let twin = generate(&plan, &theta, 1.0).unwrap();
            let broken: Vec<_> = check(&plan, &twin)
                .into_iter()
                .filter(|c| c.violations > 0)
                .map(|c| (c.kind, c.table, c.column))
                .collect();
            proptest::prop_assert!(broken.is_empty(), "{broken:?}");
            proptest::prop_assert_eq!(twin, generate(&plan, &theta, 1.0).unwrap());
        }
    }
}

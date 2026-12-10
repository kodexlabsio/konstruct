//! The path through the pipeline that carries each segment, and the facts about the data that
//! say why its rows moved.
//!
//! A segment fixes values of source columns. For each, the caller knows the source table, the
//! loader that fills it (an ingestion connector or an orchestrator task, when the graph knows
//! one), the models, files and jobs the column passes through on the way to the metric, and the
//! filters and joins that read it. This module puts them in order, once per segment, and adds the
//! facts of the data that bear on it: rows that stopped arriving, nulls that appeared, and the
//! facts the caller measured for a source.

/// What the graph says about the column a dimension reads.
#[derive(Clone, Debug, Default)]
pub struct DimensionPath {
    pub name: String,
    pub source: String,
    pub column: String,
    pub loader: Option<String>,
    /// The models, files, jobs and measures between the source and the metric, nearest first.
    pub steps: Vec<String>,
    /// The filters and joins of those steps that read the column.
    pub filters: Vec<String>,
}

/// A fact the caller measured for a source table, which holds for every segment that reads it.
#[derive(Clone, Debug)]
pub struct SourceFact {
    pub source: String,
    pub text: String,
}

/// What a segment holds, as the facts about its rows need.
#[derive(Clone, Debug)]
pub struct Rows {
    pub rows_a: f64,
    pub rows_b: f64,
    pub nulls_a: f64,
    pub nulls_b: f64,
    /// The first time in the first period, and how many distinct times the segment's rows have
    /// there (the most of any of its cells, so a lower bound): its usual spacing.
    pub first_a: Option<String>,
    pub days_a: f64,
    pub last_a: Option<String>,
    pub last_b: Option<String>,
}

/// The period's overall latest time in the data, which a segment is compared with.
#[derive(Clone, Debug, Default)]
pub struct Overall {
    pub last_a: Option<String>,
    pub last_b: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Attribution {
    /// For each source column the segment fixes: the loader, the column, the steps, then the
    /// metric. A segment of two columns passes through two paths, which share their end.
    pub paths: Vec<Vec<String>>,
    pub filters: Vec<String>,
    pub facts: Vec<String>,
}

fn push_unique(into: &mut Vec<String>, value: &str) {
    if !value.is_empty() && !into.iter().any(|v| v == value) {
        into.push(value.to_string());
    }
}

/// The day number of a time written as `YYYY-MM-DD`, with or without a time of day after it.
fn day_number(text: &str) -> Option<i64> {
    let head = text.get(..10)?;
    let mut parts = head.split('-');
    let (y, m, d): (i64, i64, i64) = (
        parts.next()?.parse().ok()?,
        parts.next()?.parse().ok()?,
        parts.next()?.parse().ok()?,
    );
    if parts.next().is_some() || !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return None;
    }
    // Days from the civil date, as in Howard Hinnant's algorithm.
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Some(era * 146_097 + doe)
}

/// Whether the segment's last row in the second period is further before the data's than its rows
/// usually are: more than twice the spacing of its days in the first period, and than how far its
/// last row there was from the data's. A segment that comes once a week is not late on the days
/// between, and one whose rhythm is not known (one day in the first period, the data's last) is not
/// said to have stopped. Times that are not dates have no rhythm to compare, and are then late when
/// they are earlier.
fn stopped_for_long(rows: &Rows, overall: &Overall, mine: &str, all: &str) -> bool {
    let (Some(last), Some(end)) = (day_number(mine), day_number(all)) else {
        return true;
    };
    let gap = (end - last) as f64;
    let spacing = match (
        rows.first_a.as_deref().and_then(day_number),
        rows.last_a.as_deref().and_then(day_number),
    ) {
        (Some(first), Some(latest)) if rows.days_a >= 2.0 => {
            Some((latest - first) as f64 / (rows.days_a - 1.0))
        }
        _ => None,
    };
    let lag = match (
        rows.last_a.as_deref().and_then(day_number),
        overall.last_a.as_deref().and_then(day_number),
    ) {
        (Some(latest), Some(end_a)) => (end_a - latest).max(0) as f64,
        _ => 0.0,
    };
    // A segment seen on one day of the first period, the data's last, shows no rhythm at all: how
    // often it comes is not known, and so neither is whether it stopped.
    if spacing.is_none() && lag == 0.0 {
        return false;
    }
    gap > 2.0 * spacing.unwrap_or(0.0).max(lag).max(1.0)
}

/// The attribution of a segment that fixes `fixed` (dimension index, value text; `None` for null).
pub fn attribute(
    metric: &str,
    paths: &[DimensionPath],
    fixed: &[(usize, Option<String>)],
    rows: &Rows,
    overall: &Overall,
    facts: &[SourceFact],
    row_facts: bool,
) -> Attribution {
    let mut out = Attribution::default();
    let mut sources: Vec<&str> = Vec::new();
    for (d, value) in fixed {
        let p = &paths[*d];
        let mut path = Vec::new();
        if let Some(loader) = &p.loader {
            push_unique(&mut path, loader);
        }
        push_unique(&mut path, &format!("{}.{}", p.source, p.column));
        for step in &p.steps {
            push_unique(&mut path, step);
        }
        push_unique(&mut path, metric);
        out.paths.push(path);
        for filter in &p.filters {
            push_unique(&mut out.filters, filter);
        }
        if !sources.contains(&p.source.as_str()) {
            sources.push(&p.source);
        }
        if value.is_none() {
            push_unique(
                &mut out.facts,
                &format!("{}.{} is null in these rows", p.source, p.column),
            );
        }
    }
    if !row_facts {
        for fact in facts {
            if sources.contains(&fact.source.as_str()) {
                push_unique(&mut out.facts, &fact.text);
            }
        }
        return out;
    }
    // Rows that stopped: the segment's latest row in the second period is before the data's.
    match (&rows.last_b, &overall.last_b) {
        (Some(mine), Some(all))
            if mine < all
                && rows.rows_b < rows.rows_a
                && stopped_for_long(rows, overall, mine, all) =>
        {
            push_unique(
                &mut out.facts,
                &format!(
                    "rows stopped arriving: the last is at {mine}, while other rows reach {all}"
                ),
            );
        }
        (None, Some(all)) if rows.rows_a > 0.0 => push_unique(
            &mut out.facts,
            &format!(
                "no rows in the second period, while other rows reach {all}{}",
                rows.last_a.as_ref().map_or(String::new(), |a| format!(
                    " (the last in the first is at {a})"
                ))
            ),
        ),
        _ => {}
    }
    let share = |nulls: f64, rows: f64| if rows > 0.0 { nulls / rows } else { 0.0 };
    let (na, nb) = (
        share(rows.nulls_a, rows.rows_a),
        share(rows.nulls_b, rows.rows_b),
    );
    // A share of nothing is no share: with no rows in the first period there is nothing to have
    // appeared against.
    if rows.rows_a > 0.0 && rows.rows_b > 0.0 && nb - na > 0.05 {
        push_unique(
            &mut out.facts,
            &format!(
                "nulls appeared in the measured column: {:.0}% of rows, from {:.0}%",
                nb * 100.0,
                na * 100.0
            ),
        );
    }
    for fact in facts {
        if sources.contains(&fact.source.as_str()) {
            push_unique(&mut out.facts, &fact.text);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn path() -> Vec<DimensionPath> {
        vec![DimensionPath {
            name: "method".into(),
            source: "raw.payments".into(),
            column: "payment_method".into(),
            loader: Some("airflow load_payments".into()),
            steps: vec!["models/orders.sql".into()],
            filters: vec!["WHERE status <> 'void'".into()],
        }]
    }

    fn rows(last_b: Option<&str>) -> Rows {
        Rows {
            rows_a: 10.0,
            rows_b: 4.0,
            nulls_a: 0.0,
            nulls_b: 0.0,
            first_a: Some("2026-01-01".into()),
            days_a: 7.0,
            last_a: Some("2026-01-07".into()),
            last_b: last_b.map(String::from),
        }
    }

    #[test]
    fn the_path_runs_from_the_loader_to_the_metric() {
        let overall = Overall {
            last_a: None,
            last_b: Some("2026-01-14".into()),
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("gift_card".into()))],
            &rows(Some("2026-01-14")),
            &overall,
            &[],
            true,
        );
        assert_eq!(
            a.paths,
            vec![vec![
                "airflow load_payments",
                "raw.payments.payment_method",
                "models/orders.sql",
                "revenue"
            ]]
        );
        assert_eq!(a.filters, vec!["WHERE status <> 'void'"]);
        assert!(a.facts.is_empty());
    }

    #[test]
    fn rows_that_stop_before_the_others_are_flagged() {
        let overall = Overall {
            last_a: None,
            last_b: Some("2026-01-14".into()),
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("gift_card".into()))],
            &rows(Some("2026-01-09")),
            &overall,
            &[],
            true,
        );
        assert!(a.facts[0].contains("stopped arriving") && a.facts[0].contains("2026-01-09"));
    }

    #[test]
    fn rows_that_come_once_a_week_have_not_stopped_when_the_week_has_not_come() {
        // The segment has one day in each week, and its last in the first week was six days before
        // the data's: in the second it is six days before the data's again, which is its rhythm.
        let overall = Overall {
            last_a: Some("2026-01-11".into()),
            last_b: Some("2026-01-18".into()),
        };
        let r = Rows {
            first_a: Some("2026-01-05".into()),
            days_a: 1.0,
            last_a: Some("2026-01-05".into()),
            ..rows(Some("2026-01-12"))
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("wholesale".into()))],
            &r,
            &overall,
            &[],
            true,
        );
        assert!(a.facts.is_empty(), "{:?}", a.facts);
    }

    #[test]
    fn a_rhythm_that_is_not_known_states_no_stop() {
        // One day in the first week, and it was the data's last: nothing says how often it comes,
        // so a gap of six days in the second week is not a stop.
        let overall = Overall {
            last_a: Some("2026-01-11".into()),
            last_b: Some("2026-01-18".into()),
        };
        let r = Rows {
            first_a: Some("2026-01-11".into()),
            days_a: 1.0,
            last_a: Some("2026-01-11".into()),
            ..rows(Some("2026-01-12"))
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("wholesale".into()))],
            &r,
            &overall,
            &[],
            true,
        );
        assert!(a.facts.is_empty(), "{:?}", a.facts);
    }

    #[test]
    fn rows_that_come_every_day_and_then_stop_for_days_have_stopped() {
        let overall = Overall {
            last_a: Some("2026-01-07".into()),
            last_b: Some("2026-01-14".into()),
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("gift_card".into()))],
            &rows(Some("2026-01-11")),
            &overall,
            &[],
            true,
        );
        assert!(a.facts[0].contains("stopped arriving"), "{:?}", a.facts);
        // One day short of the data's is within the segment's usual gaps of a day or two.
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("gift_card".into()))],
            &rows(Some("2026-01-13")),
            &overall,
            &[],
            true,
        );
        assert!(a.facts.is_empty(), "{:?}", a.facts);
    }

    #[test]
    fn a_segment_that_did_not_shrink_is_not_said_to_have_stopped() {
        let overall = Overall {
            last_a: None,
            last_b: Some("2026-01-14".into()),
        };
        let mut r = rows(Some("2026-01-09"));
        r.rows_b = r.rows_a;
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("card".into()))],
            &r,
            &overall,
            &[],
            true,
        );
        assert!(a.facts.is_empty());
    }

    #[test]
    fn a_null_segment_and_a_source_fact_are_reported() {
        let overall = Overall::default();
        let facts = [SourceFact {
            source: "raw.payments".into(),
            text: "each payment row appears 2.0 times".into(),
        }];
        let a = attribute(
            "revenue",
            &path(),
            &[(0, None)],
            &rows(None),
            &overall,
            &facts,
            true,
        );
        assert_eq!(a.facts.len(), 2);
    }
    #[test]
    fn each_column_a_segment_fixes_has_its_own_path() {
        let mut paths = path();
        paths.push(DimensionPath {
            name: "channel".into(),
            source: "raw.orders".into(),
            column: "channel".into(),
            loader: None,
            steps: vec!["models/stg_orders.sql".into(), "models/orders.sql".into()],
            filters: vec![],
        });
        let a = attribute(
            "revenue",
            &paths,
            &[(0, Some("gift_card".into())), (1, Some("web".into()))],
            &rows(None),
            &Overall::default(),
            &[],
            false,
        );
        assert_eq!(a.paths.len(), 2);
        assert!(!a.paths[0].iter().any(|s| s.contains("stg_orders")));
        assert!(a.paths[1].contains(&"models/stg_orders.sql".to_string()));
        assert_eq!(a.paths[1].last().map(String::as_str), Some("revenue"));
    }

    #[test]
    fn nulls_are_not_said_to_have_appeared_against_a_first_period_with_no_rows() {
        let mut r = rows(Some("2026-01-14"));
        r.rows_a = 0.0;
        r.nulls_b = 4.0;
        let overall = Overall {
            last_a: None,
            last_b: Some("2026-01-14".into()),
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("x".into()))],
            &r,
            &overall,
            &[],
            true,
        );
        assert!(a.facts.iter().all(|f| !f.contains("nulls")));
        let mut r = rows(Some("2026-01-14"));
        r.nulls_b = 4.0;
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("x".into()))],
            &r,
            &overall,
            &[],
            true,
        );
        assert!(a.facts.iter().any(|f| f.contains("nulls appeared")));
    }

    #[test]
    fn no_row_fact_is_stated_when_the_caller_says_the_rows_say_nothing() {
        let overall = Overall {
            last_a: None,
            last_b: Some("2026-01-14".into()),
        };
        let a = attribute(
            "revenue",
            &path(),
            &[(0, Some("gift_card".into()))],
            &rows(Some("2026-01-09")),
            &overall,
            &[],
            false,
        );
        assert!(a.facts.is_empty());
    }
}

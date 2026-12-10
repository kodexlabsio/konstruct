//! The comparison of a simulation: for each metric, its value on each of the baseline twins and
//! on each of the same twins after the intervention, and what the runs say of the change.
//!
//! The twins are paired (a run's intervened twin is its baseline with the intervention applied,
//! drawn from the same seed), so the change is judged on the difference within each pair, which
//! leaves out the variation between twins that the intervention did not cause. Intervals are
//! two-sided 95% intervals of a mean, from Student's t.

/// The two-sided 95% critical value of Student's t with `df` degrees of freedom.
pub fn t_critical(df: usize) -> f64 {
    const TABLE: [f64; 30] = [
        12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160,
        2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056,
        2.052, 2.048, 2.045, 2.042,
    ];
    match df {
        0 => f64::INFINITY,
        1..=30 => TABLE[df - 1],
        _ => {
            // The Cornish-Fisher expansion of the quantile about the normal's, good to four
            // places from 30 degrees of freedom up.
            let z: f64 = 1.959_964;
            let d = df as f64;
            z + (z.powi(3) + z) / (4.0 * d)
                + (5.0 * z.powi(5) + 16.0 * z.powi(3) + 3.0 * z) / (96.0 * d * d)
        }
    }
}

/// A mean and the 95% interval of it, or `None` bounds when there is one run.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Interval {
    pub mean: f64,
    pub low: Option<f64>,
    pub high: Option<f64>,
}

pub fn interval(values: &[f64]) -> Option<Interval> {
    let n = values.len();
    if n == 0 {
        return None;
    }
    let mean = values.iter().sum::<f64>() / n as f64;
    if n == 1 {
        return Some(Interval {
            mean,
            low: None,
            high: None,
        });
    }
    let variance = values.iter().map(|v| (v - mean).powi(2)).sum::<f64>() / (n - 1) as f64;
    let half = t_critical(n - 1) * (variance / n as f64).sqrt();
    Some(Interval {
        mean,
        low: Some(mean - half),
        high: Some(mean + half),
    })
}

/// What the runs say of one metric.
#[derive(Clone, Debug, PartialEq)]
pub struct Comparison {
    /// The runs in which the metric was measured on both sides (with a value or without).
    pub runs: usize,
    /// The baseline over the runs in which it has a value, or `None` when it has none.
    pub baseline: Option<Interval>,
    pub simulated: Option<Interval>,
    /// The mean of the within-run differences (simulated less baseline) and its interval, over the
    /// runs in which both sides have a value.
    pub change: Option<Interval>,
    /// The change as a share of the baseline mean, with its interval, when no baseline is 0.
    pub relative: Option<Interval>,
    /// Whether the value differs from its baseline in any run, or exists on one side only.
    pub moved: bool,
    /// Whether the interval of the change leaves out 0 (with one run, whether it moved); a metric
    /// that has a value on one side only is significant.
    pub significant: bool,
    /// The runs in which it had a value before and none after (an average of no rows).
    pub vanished: usize,
    /// The runs in which it had none before and a value after.
    pub appeared: usize,
}

/// Two values that differ by no more than rounding in a sum are the same.
fn same(a: f64, b: f64) -> bool {
    (a - b).abs() <= 1e-12 * a.abs().max(b.abs()).max(1.0)
}

/// Compare `simulated[i]` with `baseline[i]` over the runs in which the metric was measured on both
/// sides. A NaN is a run in which the SQL could not be run, which is left out; `None` is a run in
/// which it ran and gave no value (an average of no rows), which differs from any number.
pub fn compare_runs(baseline: &[Option<f64>], simulated: &[Option<f64>]) -> Option<Comparison> {
    let runs: Vec<(Option<f64>, Option<f64>)> = baseline
        .iter()
        .zip(simulated)
        .filter(|(b, s)| b.is_none_or(f64::is_finite) && s.is_none_or(f64::is_finite))
        .map(|(b, s)| (*b, *s))
        .collect();
    if runs.is_empty() {
        return None;
    }
    let pairs: Vec<(f64, f64)> = runs
        .iter()
        .filter_map(|(b, s)| Some(((*b)?, (*s)?)))
        .collect();
    let vanished = runs
        .iter()
        .filter(|(b, s)| b.is_some() && s.is_none())
        .count();
    let appeared = runs
        .iter()
        .filter(|(b, s)| b.is_none() && s.is_some())
        .count();
    let base: Vec<f64> = runs.iter().filter_map(|r| r.0).collect();
    let sim: Vec<f64> = runs.iter().filter_map(|r| r.1).collect();
    let diff: Vec<f64> = pairs.iter().map(|p| p.1 - p.0).collect();
    let change = interval(&diff);
    // The change as a share of the baseline is judged run by run, as each run's own ratio, so that
    // a change in proportion to the baseline (a price rise) has the same share in every run
    // whatever the baselines differ by.
    let relative = (!pairs.is_empty() && pairs.iter().all(|(b, _)| *b != 0.0))
        .then(|| {
            pairs
                .iter()
                .map(|(b, s)| (s - b) / b.abs())
                .collect::<Vec<f64>>()
        })
        .and_then(|ratios| interval(&ratios));
    let moved = vanished + appeared > 0 || pairs.iter().any(|(b, s)| !same(*b, *s));
    let significant = vanished + appeared > 0
        || match change.as_ref().map(|c| (c.low, c.high)) {
            Some((Some(low), Some(high))) => moved && (low > 0.0 || high < 0.0),
            _ => moved,
        };
    Some(Comparison {
        runs: runs.len(),
        baseline: interval(&base),
        simulated: interval(&sim),
        change,
        relative,
        moved,
        significant,
        vanished,
        appeared,
    })
}

/// [`compare_runs`] for a metric that has a value in every run it was measured.
pub fn compare(baseline: &[f64], simulated: &[f64]) -> Option<Comparison> {
    let some = |v: &[f64]| -> Vec<Option<f64>> { v.iter().map(|&x| Some(x)).collect() };
    compare_runs(&some(baseline), &some(simulated))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_critical_value_is_the_tables_and_nears_the_normals() {
        assert_eq!(t_critical(1), 12.706);
        assert_eq!(t_critical(4), 2.776);
        assert!((t_critical(40) - 2.021).abs() < 2e-3, "{}", t_critical(40));
        assert!((t_critical(120) - 1.980).abs() < 2e-3);
        assert!((t_critical(100_000) - 1.96).abs() < 1e-3);
    }

    #[test]
    fn an_interval_is_the_mean_plus_or_minus_t_standard_errors() {
        let i = interval(&[1.0, 2.0, 3.0, 4.0, 5.0]).unwrap();
        assert_eq!(i.mean, 3.0);
        let half = 2.776 * (2.5f64 / 5.0).sqrt();
        assert!((i.low.unwrap() - (3.0 - half)).abs() < 1e-9);
        assert!((i.high.unwrap() - (3.0 + half)).abs() < 1e-9);
        let one = interval(&[7.0]).unwrap();
        assert_eq!((one.low, one.high), (None, None));
        assert!(interval(&[]).is_none());
    }

    #[test]
    fn a_constant_change_has_a_zero_width_interval_that_leaves_out_zero() {
        let base = [100.0, 120.0, 90.0, 110.0, 105.0];
        let sim: Vec<f64> = base.iter().map(|b| b + 10.0).collect();
        let c = compare(&base, &sim).unwrap();
        assert!(c.moved && c.significant);
        let change = c.change.unwrap();
        assert!((change.mean - 10.0).abs() < 1e-12);
        assert!((change.low.unwrap() - 10.0).abs() < 1e-9);
        assert!((change.high.unwrap() - 10.0).abs() < 1e-9);
    }

    #[test]
    fn a_proportional_change_is_that_share_of_the_baseline() {
        let base = [100.0, 120.0, 90.0, 110.0, 105.0];
        let sim: Vec<f64> = base.iter().map(|b| b * 1.05).collect();
        let c = compare(&base, &sim).unwrap();
        let rel = c.relative.unwrap();
        assert!((rel.mean - 0.05).abs() < 1e-12);
        assert!((rel.low.unwrap() - 0.05).abs() < 1e-9);
        assert!((rel.high.unwrap() - 0.05).abs() < 1e-9);
    }

    #[test]
    fn a_metric_that_did_not_change_has_not_moved() {
        let base = [5.0, 6.0, 7.0];
        let c = compare(&base, &base).unwrap();
        assert!(!c.moved && !c.significant);
        assert_eq!(c.change.unwrap().mean, 0.0);
    }

    #[test]
    fn noise_that_straddles_zero_is_not_significant() {
        let base = [10.0, 10.0, 10.0, 10.0];
        let sim = [11.0, 9.0, 10.5, 9.5];
        let c = compare(&base, &sim).unwrap();
        assert!(c.moved);
        assert!(!c.significant);
    }

    #[test]
    fn a_run_without_a_value_is_left_out() {
        let c = compare(&[1.0, f64::NAN, 3.0], &[2.0, 5.0, 6.0]).unwrap();
        assert_eq!(c.runs, 2);
        assert!(compare(&[f64::NAN], &[1.0]).is_none());
    }

    #[test]
    fn a_value_that_vanishes_or_appears_is_a_move_and_one_that_never_existed_is_not() {
        let gone = compare_runs(&[Some(5.0), Some(6.0)], &[None, Some(6.0)]).unwrap();
        assert!(gone.moved && gone.significant);
        assert_eq!((gone.vanished, gone.appeared), (1, 0));
        assert_eq!(gone.change.unwrap().mean, 0.0);
        let all = compare_runs(&[Some(5.0)], &[None]).unwrap();
        assert!(all.moved && all.change.is_none() && all.simulated.is_none());
        assert_eq!(all.baseline.unwrap().mean, 5.0);
        let back = compare_runs(&[None], &[Some(2.0)]).unwrap();
        assert!(back.moved && back.appeared == 1);
        let neither = compare_runs(&[None, None], &[None, None]).unwrap();
        assert!(!neither.moved && neither.baseline.is_none() && neither.runs == 2);
        assert!(compare_runs(&[Some(f64::NAN)], &[None]).is_none());
    }

    #[test]
    fn a_zero_baseline_has_no_relative_change() {
        let c = compare(&[0.0, 0.0], &[1.0, 2.0]).unwrap();
        assert!(c.relative.is_none());
        let c = compare(&[1.0, 0.0], &[2.0, 2.0]).unwrap();
        assert!(c.relative.is_none());
    }
}

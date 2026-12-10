//! `konstruct twin`: a synthetic copy of the raw data a project reads, drawn from what the graph
//! knows (keys, foreign keys, types, categories, ranges, laws) and calibrated so that the
//! project's own headline numbers come out at values asked for.
//!
//! * [`plan`] reads the plan the Python side writes from the graph.
//! * [`generate`] draws every table: keys in order, foreign keys by a skewed pick of a parent,
//!   categories by weight, measures by a distribution, timestamps with weekly seasonality, and
//!   conserved totals as the sum of their children.
//! * [`check`] checks the drawn tables against the plan, on the drawn columns.
//! * [`solve`] finds the parameters (row counts, shifts of means, weights of categories) that
//!   make measured values hit targets, with minimum-norm Gauss-Newton in logarithms.
//! * [`write`] writes tables as CSV for DuckDB to load.
//!
//! Nothing here reads a warehouse or runs SQL: the Python side supplies aggregates and measures
//! what the models make of a pilot twin, and the data is only ever written to a new file.

pub mod check;
pub mod generate;
pub mod plan;
#[cfg(feature = "python")]
pub(crate) mod python;
pub(crate) mod rng;
pub mod solve;
pub mod write;

/// Laplace noise of scale `scales[i]` added to each of `values`, for differential privacy on
/// aggregates: a count has sensitivity 1, so a scale of `1 / epsilon`.
pub fn noisy(values: &[f64], scales: &[f64], seed: u64) -> Vec<f64> {
    let stream = rng::Stream::new(seed, "noise", "aggregates");
    values
        .iter()
        .zip(scales)
        .enumerate()
        .map(|(i, (v, b))| v + stream.laplace(i as u64, *b))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn noise_is_deterministic_and_has_the_scale_asked() {
        let values = vec![100.0; 20_000];
        let scales = vec![5.0; 20_000];
        let a = noisy(&values, &scales, 3);
        assert_eq!(a, noisy(&values, &scales, 3));
        assert_ne!(a, noisy(&values, &scales, 4));
        let mad = a.iter().map(|x| (x - 100.0).abs()).sum::<f64>() / a.len() as f64;
        assert!((mad - 5.0).abs() < 0.3, "{mad}");
    }

    #[test]
    fn no_scale_means_no_noise() {
        assert_eq!(noisy(&[1.0, 2.0], &[0.0, 0.0], 1), [1.0, 2.0]);
    }
}

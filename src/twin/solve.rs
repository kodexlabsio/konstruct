//! Solving for the parameters that make a set of measured values hit their targets.
//!
//! A sum is a row count times a mean, so a headline total is close to a product of the
//! parameters that feed it: its logarithm is close to linear in their logarithms. The solver
//! works in that space, finds the Jacobian once by probing each parameter, and then takes
//! minimum-norm Gauss-Newton steps, updating the Jacobian by Broyden's rank-one rule from each
//! step it takes, with a backtracking line search. A target that is exactly such a product is
//! reached in one step; a target a filter or a saturating count bends is reached in a few.
//!
//! The values come from an oracle the caller gives: the Python side generates a pilot twin and
//! runs the project's own models over it, so the formulas are the code's, not a model of them.

#[derive(Clone, Debug)]
pub struct Settings {
    /// The largest relative error of any target that counts as reached.
    pub tolerance: f64,
    pub max_iterations: usize,
    /// The most the logarithm of a parameter moves in one step.
    pub step_limit: f64,
    /// The size of the probe that finds the Jacobian, in logarithms.
    pub probe: f64,
    /// How costly it is to move each parameter (all 1 when empty): the step is the one of least
    /// cost, the sum of each squared move in logarithms times its stiffness.
    pub stiffness: Vec<f64>,
}

impl Default for Settings {
    fn default() -> Self {
        Settings {
            tolerance: 0.002,
            max_iterations: 12,
            step_limit: 3.0,
            probe: 0.05,
            stiffness: Vec::new(),
        }
    }
}

#[derive(Clone, Debug)]
pub struct Solution {
    pub theta: Vec<f64>,
    pub values: Vec<f64>,
    /// The relative error of each value against its target.
    pub errors: Vec<f64>,
    pub iterations: usize,
    pub evaluations: usize,
    pub converged: bool,
}

fn worst(values: &[f64], targets: &[f64]) -> f64 {
    values
        .iter()
        .zip(targets)
        .map(|(v, t)| (v / t - 1.0).abs())
        .fold(0.0, f64::max)
}

/// Solve `a x = b` by elimination with partial pivoting; None when `a` is singular.
pub(crate) fn solve_dense(mut a: Vec<Vec<f64>>, mut b: Vec<f64>) -> Option<Vec<f64>> {
    let n = b.len();
    for col in 0..n {
        let pivot = (col..n).max_by(|&i, &j| a[i][col].abs().total_cmp(&a[j][col].abs()))?;
        if a[pivot][col].abs() < 1e-300 {
            return None;
        }
        a.swap(col, pivot);
        b.swap(col, pivot);
        let (head, tail) = a.split_at_mut(col + 1);
        let (pivot_row, rhs) = (&head[col], b[col]);
        for (offset, row) in tail.iter_mut().enumerate() {
            let factor = row[col] / pivot_row[col];
            if factor != 0.0 {
                for (x, y) in row[col..].iter_mut().zip(&pivot_row[col..]) {
                    *x -= factor * y;
                }
                b[col + 1 + offset] -= factor * rhs;
            }
        }
    }
    let mut x = vec![0.0; n];
    for row in (0..n).rev() {
        let tail: f64 = (row + 1..n).map(|k| a[row][k] * x[k]).sum();
        x[row] = (b[row] - tail) / a[row][row];
    }
    Some(x)
}

/// The minimum-norm least-squares step `dx` with `jac dx = r` (damped a little).
fn step(jac: &[Vec<f64>], r: &[f64]) -> Option<Vec<f64>> {
    let m = jac.len();
    let p = jac.first().map_or(0, Vec::len);
    if p >= m {
        let mut gram = vec![vec![0.0; m]; m];
        for i in 0..m {
            for j in 0..m {
                gram[i][j] = (0..p).map(|k| jac[i][k] * jac[j][k]).sum();
            }
        }
        let damp = 1e-9 + 1e-8 * (0..m).map(|i| gram[i][i]).sum::<f64>() / m as f64;
        for (i, row) in gram.iter_mut().enumerate() {
            row[i] += damp;
        }
        let y = solve_dense(gram, r.to_vec())?;
        Some(
            (0..p)
                .map(|k| (0..m).map(|i| jac[i][k] * y[i]).sum())
                .collect(),
        )
    } else {
        let mut normal = vec![vec![0.0; p]; p];
        for i in 0..p {
            for j in 0..p {
                normal[i][j] = (0..m).map(|k| jac[k][i] * jac[k][j]).sum();
            }
        }
        let damp = 1e-9 + 1e-8 * (0..p).map(|i| normal[i][i]).sum::<f64>() / p as f64;
        for (i, row) in normal.iter_mut().enumerate() {
            row[i] += damp;
        }
        let rhs: Vec<f64> = (0..p)
            .map(|i| (0..m).map(|k| jac[k][i] * r[k]).sum())
            .collect();
        solve_dense(normal, rhs)
    }
}

/// Find `theta` within `low..=high` whose values hit `targets`, starting from `theta0`.
///
/// `oracle` maps a parameter vector to the value of each target, all above zero.
pub fn solve<E>(
    mut oracle: E,
    theta0: &[f64],
    low: &[f64],
    high: &[f64],
    targets: &[f64],
    settings: &Settings,
) -> Result<Solution, String>
where
    E: FnMut(&[f64]) -> Result<Vec<f64>, String>,
{
    let (m, p) = (targets.len(), theta0.len());
    if m == 0 {
        return Err("there is no target to solve for".to_string());
    }
    if low.len() != p || high.len() != p {
        return Err("the bounds and the parameters differ in number".to_string());
    }
    if let Some(t) = targets.iter().find(|t| !t.is_finite() || **t <= 0.0) {
        return Err(format!(
            "a target is {t}, and a target to calibrate to is a number above 0"
        ));
    }
    if let Some(i) =
        (0..p).find(|&i| !(low[i] > 0.0 && low[i] <= theta0[i] && theta0[i] <= high[i]))
    {
        return Err(format!("parameter {i} starts outside its bounds"));
    }
    if !settings.stiffness.is_empty() && settings.stiffness.len() != p {
        return Err("the stiffness and the parameters differ in number".to_string());
    }
    if settings
        .stiffness
        .iter()
        .any(|s| !s.is_finite() || *s <= 0.0)
    {
        return Err("a stiffness is not a number above 0".to_string());
    }
    let weight: Vec<f64> = (0..p)
        .map(|i| settings.stiffness.get(i).map_or(1.0, |s| 1.0 / s.sqrt()))
        .collect();
    // Only to keep a logarithm finite: a floor tied to the targets would flatten a value far below
    // a large target, and the solver would see no change.
    let floor = 1e-12;
    let mut evaluations = 0;
    let mut measure = |theta: &[f64], evaluations: &mut usize| -> Result<Vec<f64>, String> {
        *evaluations += 1;
        let values = oracle(theta)?;
        if values.len() != m {
            return Err(format!(
                "the oracle gave {} values for {m} targets",
                values.len()
            ));
        }
        if values.iter().any(|v| !v.is_finite()) {
            return Err("the oracle gave a value that is not a number".to_string());
        }
        Ok(values.into_iter().map(|v| v.max(floor)).collect())
    };
    let mut theta = theta0.to_vec();
    let mut values = measure(&theta, &mut evaluations)?;
    let mut best = (worst(&values, targets), theta.clone(), values.clone());
    if best.0 <= settings.tolerance {
        return Ok(finish(best, targets, 0, evaluations, true));
    }
    // The Jacobian of ln(value) in ln(theta), probed one parameter at a time.
    let mut jac = vec![vec![0.0; p]; m];
    for i in 0..p {
        let mut probe = theta.clone();
        let up = (theta[i].ln() + settings.probe).exp();
        let to = if up <= high[i] {
            up
        } else {
            (theta[i].ln() - settings.probe).exp().max(low[i])
        };
        if (to - theta[i]).abs() < f64::EPSILON * theta[i] {
            continue;
        }
        probe[i] = to;
        let moved = measure(&probe, &mut evaluations)?;
        let dx = to.ln() - theta[i].ln();
        for j in 0..m {
            jac[j][i] = (moved[j].ln() - values[j].ln()) / dx;
        }
        if worst(&moved, targets) < best.0 {
            best = (worst(&moved, targets), probe, moved);
        }
    }
    if let Some(j) = (0..m).find(|&j| jac[j].iter().all(|d| d.abs() < 1e-6)) {
        return Err(format!(
            "target {j} does not move with any parameter the plan can change"
        ));
    }
    if best.0 <= settings.tolerance {
        return Ok(finish(best, targets, 0, evaluations, true));
    }
    let mut iterations = 0;
    while iterations < settings.max_iterations {
        iterations += 1;
        let r: Vec<f64> = (0..m).map(|j| targets[j].ln() - values[j].ln()).collect();
        let scaled: Vec<Vec<f64>> = jac
            .iter()
            .map(|row| row.iter().zip(&weight).map(|(d, w)| d * w).collect())
            .collect();
        let Some(mut dx) = step(&scaled, &r) else {
            break;
        };
        dx.iter_mut().zip(&weight).for_each(|(d, w)| *d *= w);
        let biggest = dx.iter().fold(0.0f64, |a, d| a.max(d.abs()));
        if biggest > settings.step_limit {
            let shrink = settings.step_limit / biggest;
            dx.iter_mut().for_each(|d| *d *= shrink);
        }
        let current = worst(&values, targets);
        let mut accepted = None;
        let mut fraction = 1.0;
        for _ in 0..6 {
            let next: Vec<f64> = (0..p)
                .map(|i| {
                    (theta[i].ln() + fraction * dx[i])
                        .exp()
                        .clamp(low[i], high[i])
                })
                .collect();
            let seen = measure(&next, &mut evaluations)?;
            let error = worst(&seen, targets);
            if error < current {
                accepted = Some((next, seen));
                break;
            }
            if error < best.0 {
                best = (error, next, seen);
            }
            fraction /= 2.0;
        }
        let Some((next, seen)) = accepted else { break };
        // Broyden: correct the Jacobian along the step actually taken.
        let moved: Vec<f64> = (0..p).map(|i| next[i].ln() - theta[i].ln()).collect();
        let norm: f64 = moved.iter().map(|d| d * d).sum();
        if norm > 1e-18 {
            for j in 0..m {
                let predicted: f64 = (0..p).map(|i| jac[j][i] * moved[i]).sum();
                let actual = seen[j].ln() - values[j].ln();
                let gap = (actual - predicted) / norm;
                for i in 0..p {
                    jac[j][i] += gap * moved[i];
                }
            }
        }
        theta = next;
        values = seen;
        let error = worst(&values, targets);
        if error < best.0 {
            best = (error, theta.clone(), values.clone());
        }
        if error <= settings.tolerance {
            break;
        }
    }
    let converged = best.0 <= settings.tolerance;
    Ok(finish(best, targets, iterations, evaluations, converged))
}

fn finish(
    best: (f64, Vec<f64>, Vec<f64>),
    targets: &[f64],
    iterations: usize,
    evaluations: usize,
    converged: bool,
) -> Solution {
    let errors = best
        .2
        .iter()
        .zip(targets)
        .map(|(v, t)| v / t - 1.0)
        .collect();
    Solution {
        theta: best.1,
        values: best.2,
        errors,
        iterations,
        evaluations,
        converged,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_target_far_above_the_value_now_is_still_seen_to_move() {
        let solution = solve(
            |theta: &[f64]| Ok(vec![theta[0] * 3.0]),
            &[1.0],
            &[1e-4],
            &[1e18],
            &[1e15],
            &Settings::default(),
        )
        .unwrap();
        assert!(
            (solution.values[0] / 1e15 - 1.0).abs() < 0.01,
            "{:?}",
            solution.values
        );
    }

    #[test]
    fn dense_systems_are_solved_and_singular_ones_refused() {
        let x = solve_dense(vec![vec![2.0, 1.0], vec![1.0, 3.0]], vec![5.0, 10.0]).unwrap();
        assert!((x[0] - 1.0).abs() < 1e-12 && (x[1] - 3.0).abs() < 1e-12);
        assert!(solve_dense(vec![vec![1.0, 2.0], vec![2.0, 4.0]], vec![1.0, 2.0]).is_none());
    }

    #[test]
    fn a_product_of_parameters_is_reached_in_one_step() {
        // total = rows * mean: 1000 * 50 at theta = 1, and the target is 125000.
        let oracle = |t: &[f64]| Ok(vec![1000.0 * t[0] * 50.0 * t[1]]);
        let solution = solve(
            oracle,
            &[1.0, 1.0],
            &[0.001, 0.001],
            &[1000.0, 1000.0],
            &[125_000.0],
            &Settings::default(),
        )
        .unwrap();
        assert!(solution.converged);
        assert!(solution.errors[0].abs() < 1e-6, "{:?}", solution.errors);
        assert!(solution.iterations <= 1, "{}", solution.iterations);
        // The step is the smallest that does it: both parameters move by the same factor.
        assert!((solution.theta[0] - solution.theta[1]).abs() < 1e-6);
    }

    #[test]
    fn a_stiff_parameter_moves_less_than_a_free_one() {
        let oracle = |t: &[f64]| Ok(vec![100.0 * t[0] * t[1]]);
        let settings = Settings {
            stiffness: vec![1.0, 25.0],
            ..Settings::default()
        };
        let solution = solve(
            oracle,
            &[1.0, 1.0],
            &[0.01; 2],
            &[100.0; 2],
            &[400.0],
            &settings,
        )
        .unwrap();
        assert!(solution.converged);
        let (free, stiff) = (solution.theta[0].ln(), solution.theta[1].ln());
        assert!(free > 20.0 * stiff, "{free} {stiff}");
    }

    #[test]
    fn several_targets_are_each_reached() {
        // Customers count scales with theta0; the order total with theta0, theta1 and theta2.
        let oracle = |t: &[f64]| Ok(vec![100.0 * t[0], 100.0 * t[0] * 3.0 * t[1] * 40.0 * t[2]]);
        let solution = solve(
            oracle,
            &[1.0; 3],
            &[0.01; 3],
            &[100.0; 3],
            &[180.0, 900_000.0],
            &Settings::default(),
        )
        .unwrap();
        assert!(solution.converged, "{solution:?}");
        assert!(
            solution.errors.iter().all(|e| e.abs() < 0.002),
            "{:?}",
            solution.errors
        );
    }

    #[test]
    fn a_target_a_filter_bends_is_reached_by_iterating() {
        // A saturating response: not a product, so one linear step falls short.
        let oracle = |t: &[f64]| Ok(vec![1000.0 * (1.0 - (-t[0]).exp())]);
        let solution = solve(
            oracle,
            &[1.0],
            &[0.01],
            &[100.0],
            &[900.0],
            &Settings::default(),
        )
        .unwrap();
        assert!(solution.converged, "{solution:?}");
        assert!(solution.errors[0].abs() < 0.002);
        assert!(solution.iterations >= 2, "{}", solution.iterations);
    }

    #[test]
    fn the_bounds_hold_and_an_unreachable_target_is_reported_not_hidden() {
        let oracle = |t: &[f64]| Ok(vec![100.0 * t[0]]);
        let solution = solve(
            oracle,
            &[1.0],
            &[0.5],
            &[2.0],
            &[1000.0],
            &Settings::default(),
        )
        .unwrap();
        assert!(!solution.converged);
        assert!((solution.theta[0] - 2.0).abs() < 1e-9);
        assert!((solution.errors[0] + 0.8).abs() < 1e-9);
    }

    #[test]
    fn a_target_nothing_moves_and_a_target_at_or_below_zero_are_errors() {
        let flat = |_: &[f64]| Ok(vec![5.0]);
        assert!(
            solve(flat, &[1.0], &[0.1], &[10.0], &[9.0], &Settings::default())
                .unwrap_err()
                .contains("does not move")
        );
        let any = |t: &[f64]| Ok(vec![t[0]]);
        assert!(
            solve(any, &[1.0], &[0.1], &[10.0], &[0.0], &Settings::default())
                .unwrap_err()
                .contains("above 0")
        );
        assert!(solve(any, &[1.0], &[0.1], &[10.0], &[], &Settings::default()).is_err());
    }

    #[test]
    fn a_target_already_met_costs_one_evaluation() {
        let oracle = |t: &[f64]| Ok(vec![10.0 * t[0]]);
        let solution = solve(
            oracle,
            &[1.0],
            &[0.1],
            &[10.0],
            &[10.0],
            &Settings::default(),
        )
        .unwrap();
        assert_eq!(
            (
                solution.evaluations,
                solution.iterations,
                solution.converged
            ),
            (1, 0, true)
        );
    }

    #[test]
    fn an_oracle_error_is_passed_up() {
        let oracle = |_: &[f64]| Err("the models did not run".to_string());
        assert_eq!(
            solve(
                oracle,
                &[1.0],
                &[0.1],
                &[10.0],
                &[10.0],
                &Settings::default()
            )
            .unwrap_err(),
            "the models did not run"
        );
    }
}

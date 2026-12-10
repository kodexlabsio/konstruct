//! The arithmetic of a movement: a formula over additive factors, its exact Shapley split, and the
//! shift-share split of a ratio into rate and mix, both down to the cells (the finest segments).
//!
//! Every function here is exact in the sense that the pieces it returns add up to the change of
//! the formula's value between the two periods, up to the rounding of `f64` (sums are compensated,
//! so the error is a few units in the last place of the largest term, not of their number).

use std::fmt;

/// One token of a formula in reverse Polish notation. A variable is the sum of one factor's
/// per-row value over a period: a `SUM`, a `COUNT`, or the numerator or denominator of an average.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Tok {
    Var(usize),
    Const(f64),
    Add,
    Sub,
    Mul,
    Div,
}

/// A formula that evaluated to something that is not a number, or was not well formed.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Error(pub String);

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Error {}

/// The most factors whose subsets Shapley enumerates (2^12 evaluations).
pub const MAX_FACTORS: usize = 12;

/// A well formed formula, whose variables are `0..vars()`.
#[derive(Clone, Debug, PartialEq)]
pub struct Formula {
    toks: Vec<Tok>,
    vars: usize,
}

impl Formula {
    /// Check that `toks` leave exactly one value on the stack, and count the variables.
    pub fn new(toks: Vec<Tok>) -> Result<Self, Error> {
        let mut depth = 0usize;
        let mut vars = 0usize;
        for tok in &toks {
            match tok {
                Tok::Var(i) => {
                    vars = vars.max(i + 1);
                    depth += 1;
                }
                Tok::Const(_) => depth += 1,
                _ => {
                    if depth < 2 {
                        return Err(Error("the formula is not well formed".into()));
                    }
                    depth -= 1;
                }
            }
        }
        if depth != 1 {
            return Err(Error("the formula is not well formed".into()));
        }
        if vars == 0 {
            return Err(Error(
                "the formula reads no sum, count or average, so there is nothing to split".into(),
            ));
        }
        if vars > MAX_FACTORS {
            return Err(Error(format!(
                "the formula has {vars} aggregates; at most {MAX_FACTORS} are decomposed"
            )));
        }
        Ok(Self { toks, vars })
    }

    pub fn vars(&self) -> usize {
        self.vars
    }

    /// The value at `x`, one number per variable. A division by zero is an error: the movement
    /// of a value that is undefined in a period has no decomposition.
    pub fn eval(&self, x: &[f64]) -> Result<f64, Error> {
        let mut stack: Vec<f64> = Vec::with_capacity(8);
        for tok in &self.toks {
            match *tok {
                Tok::Var(i) => stack.push(x[i]),
                Tok::Const(c) => stack.push(c),
                op => {
                    let (b, a) = (stack.pop().unwrap_or(0.0), stack.pop().unwrap_or(0.0));
                    stack.push(match op {
                        Tok::Add => a + b,
                        Tok::Sub => a - b,
                        Tok::Mul => a * b,
                        _ => {
                            if b == 0.0 {
                                return Err(Error("the formula divides by zero".into()));
                            }
                            a / b
                        }
                    });
                }
            }
        }
        let value = stack.pop().unwrap_or(f64::NAN);
        if value.is_finite() {
            Ok(value)
        } else {
            Err(Error("the formula is not a finite number".into()))
        }
    }

    /// `(numerator, denominator, scale)` when the formula is `scale * x_n / x_d`, however the
    /// constants are placed: `100 * N / D` (which parses as `(100 * N) / D`), `N / D * 100`,
    /// `N / (D / 100)` and `N / (2 * D)` are all ratios.
    pub fn ratio(&self) -> Option<(usize, usize, f64)> {
        let mut stack: Vec<Node> = Vec::new();
        for tok in &self.toks {
            match *tok {
                Tok::Var(i) => stack.push(Node::Var(i)),
                Tok::Const(c) => stack.push(Node::Const(c)),
                op => {
                    let (b, a) = (stack.pop()?, stack.pop()?);
                    stack.push(Node::Op(op, Box::new(a), Box::new(b)));
                }
            }
        }
        let root = stack.pop()?;
        ratio_of(&root)
    }

    /// Whether the formula is one variable and nothing else.
    pub fn is_single(&self) -> bool {
        matches!(self.toks[..], [Tok::Var(_)])
    }
}

/// A formula as a tree, to recognise its shape.
enum Node {
    Var(usize),
    Const(f64),
    Op(Tok, Box<Node>, Box<Node>),
}

/// `(variable, factor)` when the node is `factor`, or `factor * x_variable`, with constants only
/// besides the one variable.
fn scaled(node: &Node) -> Option<(Option<usize>, f64)> {
    match node {
        Node::Var(i) => Some((Some(*i), 1.0)),
        Node::Const(c) => Some((None, *c)),
        Node::Op(Tok::Mul, l, r) => {
            let ((lv, lc), (rv, rc)) = (scaled(l)?, scaled(r)?);
            match (lv, rv) {
                (Some(_), Some(_)) => None,
                (v, None) | (None, v) => Some((v, lc * rc)),
            }
        }
        Node::Op(Tok::Div, l, r) => {
            let ((lv, lc), (rv, rc)) = (scaled(l)?, scaled(r)?);
            (rv.is_none() && rc != 0.0).then_some((lv, lc / rc))
        }
        Node::Op(..) => None,
    }
}

fn ratio_of(node: &Node) -> Option<(usize, usize, f64)> {
    let Node::Op(op, l, r) = node else {
        return None;
    };
    match op {
        Tok::Div => {
            let ((nv, nc), (dv, dc)) = (scaled(l)?, scaled(r)?);
            let (n, d) = (nv?, dv?);
            (n != d && dc != 0.0).then_some((n, d, nc / dc))
        }
        Tok::Mul => {
            if let (Some((None, c)), Some((n, d, k))) = (scaled(l), ratio_of(r)) {
                return Some((n, d, c * k));
            }
            if let (Some((n, d, k)), Some((None, c))) = (ratio_of(l), scaled(r)) {
                return Some((n, d, c * k));
            }
            None
        }
        _ => None,
    }
}

/// Neumaier's compensated sum.
pub fn ksum<I: IntoIterator<Item = f64>>(values: I) -> f64 {
    let (mut sum, mut carry) = (0.0f64, 0.0f64);
    for v in values {
        let t = sum + v;
        carry += if sum.abs() >= v.abs() {
            (sum - t) + v
        } else {
            (v - t) + sum
        };
        sum = t;
    }
    sum + carry
}

/// The Shapley value of each factor for the change of `f` from `a` to `b`: the average, over the
/// orders in which the factors move from their old to their new total, of the change each one
/// causes when it moves. The values add up to `f(b) - f(a)`, and a factor that does not change has
/// the value 0.
///
/// A formula can be undefined at a mixed state (`x / (y - z)` when `y` has moved and `z` has not
/// yet). Orders that pass through such a state are left out of the average, which stays exact
/// because every order that remains adds up to the change; the second value says whether any was
/// left out. When no order is defined throughout, there is no split.
pub fn shapley(f: &Formula, a: &[f64], b: &[f64]) -> Result<(Vec<f64>, bool), Error> {
    let k = f.vars();
    let moving: Vec<usize> = (0..k).filter(|&i| a[i] != b[i]).collect();
    let m = moving.len();
    let mut phi = vec![0.0; k];
    if m == 0 {
        return Ok((phi, false));
    }
    let mut x = a.to_vec();
    let mut value_of: Vec<Option<f64>> = vec![None; 1 << m];
    for (mask, slot) in value_of.iter_mut().enumerate() {
        for (bit, &i) in moving.iter().enumerate() {
            x[i] = if mask >> bit & 1 == 1 { b[i] } else { a[i] };
        }
        *slot = f.eval(&x).ok();
    }
    let full = (1usize << m) - 1;
    let (Some(_), Some(_)) = (value_of[0], value_of[full]) else {
        return Err(Error("the formula is undefined in a period".into()));
    };
    if value_of.iter().all(Option::is_some) {
        // Weight of a coalition of size s among m players: s! (m - s - 1)! / m!
        let mut fact = vec![1.0f64; m + 1];
        for i in 1..=m {
            fact[i] = fact[i - 1] * i as f64;
        }
        let at = |mask: usize| value_of[mask].unwrap_or(0.0);
        for (bit, &i) in moving.iter().enumerate() {
            let mut terms = Vec::with_capacity(1 << (m - 1));
            for mask in 0..=full {
                if mask >> bit & 1 == 1 {
                    continue;
                }
                let s = mask.count_ones() as usize;
                let weight = fact[s] * fact[m - s - 1] / fact[m];
                terms.push(weight * (at(mask | 1 << bit) - at(mask)));
            }
            phi[i] = ksum(terms);
        }
        return Ok((phi, false));
    }
    // Count the orders that stay defined, forward from nothing moved and backward from all moved.
    let mut forward = vec![0.0f64; 1 << m];
    forward[0] = 1.0;
    for mask in 1..=full {
        if value_of[mask].is_some() {
            forward[mask] = (0..m)
                .filter(|bit| mask >> bit & 1 == 1)
                .map(|bit| forward[mask ^ 1 << bit])
                .sum();
        }
    }
    let mut backward = vec![0.0f64; 1 << m];
    backward[full] = 1.0;
    for mask in (0..full).rev() {
        if value_of[mask].is_some() {
            backward[mask] = (0..m)
                .filter(|bit| mask >> bit & 1 == 0)
                .map(|bit| backward[mask | 1 << bit])
                .sum();
        }
    }
    let orders = forward[full];
    if orders == 0.0 {
        return Err(Error(
            "the formula is undefined at some state in every order the sums can change in".into(),
        ));
    }
    for (bit, &i) in moving.iter().enumerate() {
        let mut terms = Vec::new();
        for mask in 0..=full {
            if mask >> bit & 1 == 1 {
                continue;
            }
            let up = mask | 1 << bit;
            if let (Some(low), Some(high)) = (value_of[mask], value_of[up]) {
                let through = forward[mask] * backward[up];
                if through > 0.0 {
                    terms.push(through * (high - low) / orders);
                }
            }
        }
        phi[i] = ksum(terms);
    }
    Ok((phi, true))
}

/// How the change was split.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Method {
    /// One aggregate: each cell's change in it.
    Additive,
    /// Several aggregates: Shapley values over them, each shared among the cells by that
    /// aggregate's own change.
    Shapley,
    /// A ratio: the shift-share split into the rate within each cell and the mix between cells.
    RateMix,
}

impl Method {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Additive => "additive",
            Self::Shapley => "shapley",
            Self::RateMix => "rate_mix",
        }
    }
}

/// The cells' totals for the two periods: `a[i][c]` is factor `i`'s sum over the rows of cell `c`
/// in the first period, `b[i][c]` in the second.
pub struct Totals<'a> {
    pub a: &'a [Vec<f64>],
    pub b: &'a [Vec<f64>],
}

/// The split of one change over the cells.
#[derive(Clone, Debug)]
pub struct Decomposition {
    pub method: Method,
    /// Why not the method a reader would expect, when it fell back.
    pub note: Option<String>,
    pub value_a: f64,
    pub value_b: f64,
    pub change: f64,
    /// Each factor's total in the two periods.
    pub total_a: Vec<f64>,
    pub total_b: Vec<f64>,
    /// The Shapley value of each factor.
    pub factor_effects: Vec<f64>,
    /// Each cell's share of the change; they add up to `change`.
    pub cells: Vec<f64>,
    /// For a ratio, the part of the change within cells (their rates) and between them (their mix).
    pub rate_effect: Option<f64>,
    pub mix_effect: Option<f64>,
    /// `change` less the sum of the cells' shares.
    pub closure_error: f64,
    /// `(numerator, denominator, scale)` when the formula is a ratio of two sums.
    pub ratio: Option<(usize, usize, f64)>,
}

/// Split the change of `f` between the two periods over the cells.
pub fn decompose(f: &Formula, t: &Totals<'_>) -> Result<Decomposition, Error> {
    let k = f.vars();
    let n = t.a.first().map_or(0, Vec::len);
    let total_a: Vec<f64> = (0..k).map(|i| ksum(t.a[i].iter().copied())).collect();
    let total_b: Vec<f64> = (0..k).map(|i| ksum(t.b[i].iter().copied())).collect();
    let value_a = f.eval(&total_a)?;
    let value_b = f.eval(&total_b)?;
    let change = value_b - value_a;
    let (factor_effects, partial) = shapley(f, &total_a, &total_b)?;
    let mut note = partial.then(|| {
        "some orders in which the sums change pass through a state where the formula divides by \
         zero; they are left out of the average"
            .to_string()
    });
    let mut method = if f.is_single() {
        Method::Additive
    } else {
        Method::Shapley
    };
    let mut rate_mix = None;
    if let Some((num, den, scale)) = f.ratio() {
        match rate_and_mix(t, num, den, scale, &total_a, &total_b, n) {
            Some(split) => {
                method = Method::RateMix;
                rate_mix = Some(split);
            }
            None => {
                note.get_or_insert_with(|| {
                    "a segment has a numerator and no denominator in one period, so its rate is \
                     undefined and the change is split by Shapley values instead"
                        .to_string()
                });
            }
        }
    }
    let (cells, rate_effect, mix_effect) = match rate_mix {
        Some((cells, rate, mix)) => (cells, Some(rate), Some(mix)),
        None if method == Method::Additive => {
            // One aggregate: each cell's own change, with no division to round.
            ((0..n).map(|c| t.b[0][c] - t.a[0][c]).collect(), None, None)
        }
        None => {
            let mut cells = vec![0.0; n];
            for i in 0..k {
                let delta = total_b[i] - total_a[i];
                if delta == 0.0 || factor_effects[i] == 0.0 {
                    continue;
                }
                let per_unit = factor_effects[i] / delta;
                for (c, cell) in cells.iter_mut().enumerate() {
                    *cell += per_unit * (t.b[i][c] - t.a[i][c]);
                }
            }
            (cells, None, None)
        }
    };
    let closure_error = change - ksum(cells.iter().copied());
    Ok(Decomposition {
        method,
        note,
        value_a,
        value_b,
        change,
        total_a,
        total_b,
        factor_effects,
        cells,
        rate_effect,
        mix_effect,
        closure_error,
        ratio: f.ratio(),
    })
}

/// The shift-share split of `scale * N / D`. With weight `w = D_c / D` and rate `r = N_c / D_c` for
/// each cell `c`, `w_b r_b - w_a r_a = (w_b - w_a) r_mid + w_mid (r_b - r_a)` exactly, where `_mid`
/// is the mean of the two periods. The first term is the mix (centred on the mean ratio, which
/// changes nothing since the weights' changes sum to zero) and the second the rate. A cell with no
/// denominator in one period takes its rate from the other, so its whole change is mix.
fn rate_and_mix(
    t: &Totals<'_>,
    num: usize,
    den: usize,
    scale: f64,
    total_a: &[f64],
    total_b: &[f64],
    cells: usize,
) -> Option<(Vec<f64>, f64, f64)> {
    let (da, db) = (total_a[den], total_b[den]);
    if da == 0.0 || db == 0.0 {
        return None;
    }
    let mid = (total_a[num] / da + total_b[num] / db) / 2.0;
    let (mut rate, mut mix, mut shares) = (Vec::new(), Vec::new(), Vec::with_capacity(cells));
    for c in 0..cells {
        let (na, nb) = (t.a[num][c], t.b[num][c]);
        let (xa, xb) = (t.a[den][c], t.b[den][c]);
        if (xa == 0.0 && na != 0.0) || (xb == 0.0 && nb != 0.0) {
            return None;
        }
        let (wa, wb) = (xa / da, xb / db);
        let ra = if xa != 0.0 {
            na / xa
        } else if xb != 0.0 {
            nb / xb
        } else {
            0.0
        };
        let rb = if xb != 0.0 { nb / xb } else { ra };
        let r_mid = (ra + rb) / 2.0;
        let rate_c = scale * (wa + wb) / 2.0 * (rb - ra);
        let mix_c = scale * (wb - wa) * (r_mid - mid);
        rate.push(rate_c);
        mix.push(mix_c);
        shares.push(rate_c + mix_c);
    }
    Some((shares, ksum(rate), ksum(mix)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    fn ratio() -> Formula {
        Formula::new(vec![Tok::Var(0), Tok::Var(1), Tok::Div]).unwrap()
    }

    #[test]
    fn a_malformed_formula_is_refused() {
        assert!(Formula::new(vec![Tok::Add]).is_err());
        assert!(Formula::new(vec![Tok::Var(0), Tok::Var(1)]).is_err());
        assert!(Formula::new(vec![]).is_err());
    }

    #[test]
    fn division_by_zero_is_an_error_not_infinity() {
        assert!(ratio().eval(&[1.0, 0.0]).is_err());
    }

    #[test]
    fn shapley_of_a_product_splits_the_interaction_evenly() {
        // 2 * 3 = 6 to 4 * 5 = 20: change 14; the first factor alone adds 6, the second alone 4,
        // and the interaction 4 is shared: 6 + 2 = 8 and 4 + 2 = 6.
        let f = Formula::new(vec![Tok::Var(0), Tok::Var(1), Tok::Mul]).unwrap();
        let (phi, _) = shapley(&f, &[2.0, 3.0], &[4.0, 5.0]).unwrap();
        assert!((phi[0] - 8.0).abs() < 1e-12 && (phi[1] - 6.0).abs() < 1e-12);
    }

    #[test]
    fn an_unchanged_factor_has_no_effect() {
        let f = Formula::new(vec![Tok::Var(0), Tok::Var(1), Tok::Mul]).unwrap();
        let (phi, _) = shapley(&f, &[2.0, 3.0], &[2.0, 5.0]).unwrap();
        assert_eq!(phi[0], 0.0);
        assert!((phi[1] - 4.0).abs() < 1e-12);
    }

    #[test]
    fn a_ratio_splits_into_rate_and_mix_exactly() {
        // Two cells. A: cell0 10/10 (rate 1), cell1 0/10 (rate 0); B: cell0 10/10, cell1 10/30.
        let a = [vec![10.0, 0.0], vec![10.0, 10.0]];
        let b = [vec![10.0, 10.0], vec![10.0, 30.0]];
        let d = decompose(&ratio(), &Totals { a: &a, b: &b }).unwrap();
        assert_eq!(d.method, Method::RateMix);
        assert!((d.value_a - 0.5).abs() < 1e-12 && (d.value_b - 0.5).abs() < 1e-12);
        assert!(d.change.abs() < 1e-12);
        // The rate rose in cell1 and its weight rose from 1/2 to 3/4: the two effects cancel in
        // total only through the mix.
        assert!(d.rate_effect.unwrap() > 0.0 && d.mix_effect.unwrap() < 0.0);
        assert!(d.closure_error.abs() < 1e-12);
    }

    #[test]
    fn a_cell_with_a_numerator_and_no_denominator_falls_back_to_shapley() {
        let a = [vec![5.0, 1.0], vec![10.0, 0.0]];
        let b = [vec![6.0, 1.0], vec![10.0, 5.0]];
        let d = decompose(&ratio(), &Totals { a: &a, b: &b }).unwrap();
        assert_eq!(d.method, Method::Shapley);
        assert!(d.note.is_some());
        assert!(d.closure_error.abs() < 1e-9);
    }

    #[test]
    fn a_sum_is_split_by_each_cells_own_change() {
        let f = Formula::new(vec![Tok::Var(0)]).unwrap();
        let a = [vec![1.0, 2.0, 3.0]];
        let b = [vec![1.0, 0.5, 9.0]];
        let d = decompose(&f, &Totals { a: &a, b: &b }).unwrap();
        assert_eq!(d.method, Method::Additive);
        assert_eq!(d.cells, vec![0.0, -1.5, 6.0]);
        assert_eq!(d.change, 4.5);
    }

    #[test]
    fn a_formula_with_no_variable_is_refused_not_indexed() {
        assert!(Formula::new(vec![Tok::Const(2.0)]).is_err());
        assert!(Formula::new(vec![Tok::Const(2.0), Tok::Const(3.0), Tok::Mul]).is_err());
    }

    #[test]
    fn a_ratio_is_recognised_wherever_its_constant_stands() {
        use Tok::{Const, Div, Mul, Var};
        let f = |t: Vec<Tok>| Formula::new(t).unwrap().ratio();
        assert_eq!(f(vec![Var(0), Var(1), Div]), Some((0, 1, 1.0)));
        // 100.0 * SUM(ok) / COUNT(*) parses as (100 * N) / D.
        assert_eq!(
            f(vec![Const(100.0), Var(0), Mul, Var(1), Div]),
            Some((0, 1, 100.0))
        );
        assert_eq!(
            f(vec![Var(0), Const(100.0), Mul, Var(1), Div]),
            Some((0, 1, 100.0))
        );
        assert_eq!(
            f(vec![Var(0), Var(1), Div, Const(100.0), Mul]),
            Some((0, 1, 100.0))
        );
        assert_eq!(
            f(vec![Const(100.0), Var(0), Var(1), Div, Mul]),
            Some((0, 1, 100.0))
        );
        assert_eq!(
            f(vec![Var(0), Var(1), Const(2.0), Mul, Div]),
            Some((0, 1, 0.5))
        );
        assert_eq!(f(vec![Var(0), Var(0), Div]), None);
        assert_eq!(f(vec![Var(0), Var(1), Mul]), None);
    }

    #[test]
    fn a_percentage_splits_into_rate_and_mix_like_the_plain_ratio() {
        use Tok::{Const, Div, Mul, Var};
        let percent = Formula::new(vec![Const(100.0), Var(0), Mul, Var(1), Div]).unwrap();
        let a = [vec![10.0, 0.0], vec![10.0, 10.0]];
        let b = [vec![10.0, 10.0], vec![10.0, 30.0]];
        let d = decompose(&percent, &Totals { a: &a, b: &b }).unwrap();
        assert_eq!(d.method, Method::RateMix);
        assert!((d.value_a - 50.0).abs() < 1e-9);
        assert!(d.closure_error.abs() < 1e-9);
    }

    #[test]
    fn a_formula_that_divides_by_zero_in_some_orders_is_split_over_the_others() {
        use Tok::{Div, Sub, Var};
        // x / (y - z). Moving y first makes y - z zero, moving z first does not.
        let f = Formula::new(vec![Var(0), Var(1), Var(2), Sub, Div]).unwrap();
        let (a, b) = ([10.0, 5.0, 2.0], [20.0, 2.0, 4.0]);
        let (phi, partial) = shapley(&f, &a, &b).unwrap();
        assert!(partial);
        let change = f.eval(&b).unwrap() - f.eval(&a).unwrap();
        assert!((phi.iter().sum::<f64>() - change).abs() < 1e-9);
        // The same through the whole decomposition: one cell, so it takes it all, and says why.
        let (ca, cb) = (
            [vec![10.0], vec![5.0], vec![2.0]],
            [vec![20.0], vec![2.0], vec![4.0]],
        );
        let d = decompose(&f, &Totals { a: &ca, b: &cb }).unwrap();
        assert!(
            d.note
                .as_deref()
                .is_some_and(|n| n.contains("divides by zero"))
        );
        assert!(d.closure_error.abs() < 1e-9);
    }

    #[test]
    fn a_formula_undefined_in_every_order_is_an_error_not_a_panic() {
        use Tok::{Div, Sub, Var};
        let f = Formula::new(vec![Var(0), Var(1), Var(2), Sub, Div]).unwrap();
        // Both intermediate states divide by zero.
        assert!(shapley(&f, &[10.0, 5.0, 2.0], &[20.0, 2.0, 5.0]).is_err());
    }

    fn cells(max: usize) -> impl Strategy<Value = Vec<(f64, f64, f64, f64)>> {
        // Integer-valued, so a zero denominator with a numerator and a ratio both arise.
        prop::collection::vec((0u32..50, 0u32..50, 0u32..50, 0u32..50), 1..max).prop_map(|v| {
            v.into_iter()
                .map(|(a, b, c, d)| (f64::from(a), f64::from(b), f64::from(c), f64::from(d)))
                .collect()
        })
    }

    proptest! {
        #[test]
        fn the_cells_of_a_ratio_always_add_up_to_its_change(rows in cells(40)) {
            let a = [rows.iter().map(|r| r.0).collect::<Vec<_>>(), rows.iter().map(|r| r.1 + 1.0).collect()];
            let b = [rows.iter().map(|r| r.2).collect::<Vec<_>>(), rows.iter().map(|r| r.3 + 1.0).collect()];
            let d = decompose(&ratio(), &Totals { a: &a, b: &b }).unwrap();
            let scale = d.value_a.abs().max(d.value_b.abs()).max(1.0);
            prop_assert!(d.closure_error.abs() <= 1e-9 * scale, "{d:?}");
            prop_assert!((ksum(d.cells.iter().copied()) - d.change).abs() <= 1e-9 * scale);
            if let (Some(rate), Some(mix)) = (d.rate_effect, d.mix_effect) {
                prop_assert!((rate + mix - d.change).abs() <= 1e-9 * scale);
            }
        }

        #[test]
        fn a_ratio_with_empty_denominators_still_closes(rows in cells(30)) {
            // Denominators that are zero in some cells and periods: rate/mix may not apply, and
            // the split must still close.
            let a = [rows.iter().map(|r| r.0).collect::<Vec<_>>(), rows.iter().map(|r| if r.1 < 10.0 { 0.0 } else { r.1 }).collect()];
            let b = [rows.iter().map(|r| r.2).collect::<Vec<_>>(), rows.iter().map(|r| r.3 + 5.0).collect()];
            let sum_den: f64 = a[1].iter().sum();
            prop_assume!(sum_den > 0.0);
            let d = decompose(&ratio(), &Totals { a: &a, b: &b }).unwrap();
            let scale = d.value_a.abs().max(d.value_b.abs()).max(1.0);
            prop_assert!(d.closure_error.abs() <= 1e-9 * scale, "{d:?}");
        }

        #[test]
        fn the_cells_of_a_product_always_add_up_to_its_change(rows in cells(40)) {
            let f = Formula::new(vec![Tok::Var(0), Tok::Var(1), Tok::Mul, Tok::Var(2), Tok::Div]).unwrap();
            let a = [
                rows.iter().map(|r| r.0).collect::<Vec<_>>(),
                rows.iter().map(|r| r.1).collect(),
                rows.iter().map(|r| r.2 + 1.0).collect(),
            ];
            let b = [
                rows.iter().map(|r| r.1).collect::<Vec<_>>(),
                rows.iter().map(|r| r.3).collect(),
                rows.iter().map(|r| r.0 + 2.0).collect(),
            ];
            let d = decompose(&f, &Totals { a: &a, b: &b });
            let d = match d { Ok(d) => d, Err(_) => return Ok(()) };
            let scale = d.value_a.abs().max(d.value_b.abs()).max(1.0);
            prop_assert!(d.closure_error.abs() <= 1e-9 * scale, "{d:?}");
            let phi: f64 = d.factor_effects.iter().sum();
            prop_assert!((phi - d.change).abs() <= 1e-9 * scale);
        }

        #[test]
        fn the_cells_of_a_sum_close_for_negative_and_fractional_values(
            rows in prop::collection::vec((-4000i32..4000, -4000i32..4000), 1..40),
        ) {
            let f = Formula::new(vec![Tok::Var(0)]).unwrap();
            let a = [rows.iter().map(|r| f64::from(r.0) / 8.0).collect::<Vec<_>>()];
            let b = [rows.iter().map(|r| f64::from(r.1) / 8.0).collect::<Vec<_>>()];
            let d = decompose(&f, &Totals { a: &a, b: &b }).unwrap();
            let scale = d.value_a.abs().max(d.value_b.abs()).max(1.0);
            prop_assert!(d.closure_error.abs() <= 1e-9 * scale, "{d:?}");
        }

        #[test]
        fn a_signed_fractional_ratio_closes_whatever_method_splits_it(
            rows in prop::collection::vec((-400i32..400, -400i32..400, -400i32..400, -400i32..400), 1..30),
        ) {
            let a = [
                rows.iter().map(|r| f64::from(r.0) / 8.0).collect::<Vec<_>>(),
                rows.iter().map(|r| f64::from(r.1) / 8.0).collect(),
            ];
            let b = [
                rows.iter().map(|r| f64::from(r.2) / 8.0).collect::<Vec<_>>(),
                rows.iter().map(|r| f64::from(r.3) / 8.0).collect(),
            ];
            // A zero denominator has no ratio at all: that is an error, never a wrong split.
            if let Ok(d) = decompose(&ratio(), &Totals { a: &a, b: &b }) {
                let scale = d.value_a.abs().max(d.value_b.abs()).max(1.0);
                prop_assert!(d.closure_error.abs() <= 1e-6 * scale, "{d:?}");
            }
        }

        #[test]
        fn a_signed_fractional_product_over_a_difference_closes_or_is_refused(
            rows in prop::collection::vec((-400i32..400, -400i32..400, -400i32..400, -400i32..400), 1..20),
        ) {
            use Tok::{Div, Sub, Var};
            let f = Formula::new(vec![Var(0), Var(1), Var(2), Sub, Div]).unwrap();
            let col = |at: usize| {
                rows.iter()
                    .map(|r| f64::from([r.0, r.1, r.2, r.3][at]) / 8.0)
                    .collect::<Vec<_>>()
            };
            let a = [col(0), col(1), col(2)];
            let b = [col(3), col(0), col(1)];
            if let Ok(d) = decompose(&f, &Totals { a: &a, b: &b }) {
                let scale = d.value_a.abs().max(d.value_b.abs()).max(1.0);
                prop_assert!(d.closure_error.abs() <= 1e-6 * scale, "{d:?}");
            }
        }

        #[test]
        fn the_cells_of_a_sum_are_their_changes(rows in cells(40)) {
            let f = Formula::new(vec![Tok::Var(0)]).unwrap();
            let a = [rows.iter().map(|r| r.0).collect::<Vec<_>>()];
            let b = [rows.iter().map(|r| r.2).collect::<Vec<_>>()];
            let d = decompose(&f, &Totals { a: &a, b: &b }).unwrap();
            for (i, c) in d.cells.iter().enumerate() {
                prop_assert_eq!(*c, b[0][i] - a[0][i]);
            }
        }
    }
}

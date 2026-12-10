//! The search for the fewest segments that explain a change.
//!
//! A *cell* is one combination of values of every dimension, with the share of the change that
//! [`super::arith`] gave it. A *segment* fixes some dimensions to values and leaves the rest free;
//! it holds the cells that agree, and its contribution is the sum of theirs. The lattice of
//! segments is searched greedily: each round scores every segment of up to `max_depth` dimensions
//! over the cells not yet explained, takes the best, and removes its cells, so the segments chosen
//! are disjoint and their contributions add up.
//!
//! The score is the segment's contribution times its purity, `(sum of shares)^2 / (sum of absolute
//! shares)`: a segment whose cells all move the same way scores its whole contribution, one that
//! mixes ups and downs scores less, so the whole table (which holds everything) never wins over a
//! pure part of it. Size does not enter the score, so a small segment that fell to nothing never
//! outranks a large one that carries more of the change. Among the segments within 5% of the best,
//! the one whose own first factor moved most in proportion is taken (the lift, which is unitless),
//! and among those within 5% of that lift the least specific: a segment with fewer constraints that
//! also holds rows which did not move is the cause and its surroundings, not the cause.
//!
//! The segment taken is then *refined*: a segment that holds the change only because it holds
//! everything (a status that nearly every row has, with the cause inside it) is replaced by the part
//! of it that carries most of its contribution and moves in greater proportion, and a segment that
//! carries the same change with fewer constraints is preferred to one with more, so the answer is
//! the cause and not the container. A constraint is dropped only when the rows it adds are few, or
//! the segment moved as much in proportion without it; and a segment is looked inside only when it
//! holds most of the rows left, so that a region that fell is not replaced by the method most of its
//! fall is in.
//!
//! The search stops when the segments explain the target share of the *gross* movement, the sum of
//! the cells' absolute shares: the net change can be close to zero while the cells move a lot, and
//! a share of it is then unbounded and says nothing.

use std::collections::HashMap;
use std::hash::{BuildHasherDefault, Hasher};
use std::time::{Duration, Instant};

/// One dimension: a code per cell into its dictionary of values (`None` is a null).
#[derive(Clone, Debug)]
pub struct Dimension {
    pub name: String,
    pub codes: Vec<u32>,
    pub dictionary: Vec<Option<String>>,
}

/// What a search is asked for.
#[derive(Clone, Debug)]
pub struct Options {
    /// The most segments returned.
    pub max_segments: usize,
    /// The most dimensions one segment fixes.
    pub max_depth: usize,
    /// Stop when this share of the gross movement (the sum of the cells' absolute shares) is
    /// explained, each segment counted by its absolute contribution.
    pub target: f64,
    /// The time the search may take; what it has found by then is returned, marked cut short.
    pub budget: Duration,
    /// How many threads score the lattice.
    pub threads: usize,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            max_segments: 5,
            max_depth: 3,
            target: 0.9,
            budget: Duration::from_secs(10),
            threads: 2,
        }
    }
}

/// A segment chosen: the dimensions it fixes, as `(dimension, code)`, and the cells it holds.
#[derive(Clone, Debug, PartialEq)]
pub struct Found {
    pub fixed: Vec<(usize, u32)>,
    pub cells: Vec<u32>,
    pub contribution: f64,
    /// `|sum| / sum of absolute shares`: 1 when every cell moves the same way.
    pub purity: f64,
}

/// The segments, in the order chosen.
#[derive(Clone, Debug, Default)]
pub struct Search {
    pub found: Vec<Found>,
    /// Segments scored.
    pub scored: u64,
    /// Whether the time ran out before the search was done.
    pub cut_short: bool,
}

#[derive(Default)]
struct Identity(u64);

impl Hasher for Identity {
    fn finish(&self) -> u64 {
        self.0
    }
    fn write(&mut self, bytes: &[u8]) {
        for &b in bytes {
            self.0 = (self.0 ^ u64::from(b)).wrapping_mul(0x100_0000_01b3);
        }
    }
    fn write_u64(&mut self, k: u64) {
        let k = (k ^ (k >> 32)).wrapping_mul(0x9e37_79b9_7f4a_7c15);
        self.0 = k ^ (k >> 29);
    }
}

/// What the cells of one segment add up to while the table is built.
#[derive(Default)]
struct Tally {
    sum: f64,
    abs: f64,
    before: f64,
    after: f64,
    held: f64,
}

impl Tally {
    fn add(&mut self, share: f64, move_: (f64, f64)) {
        self.sum += share;
        self.abs += share.abs();
        self.before += move_.0;
        self.after += move_.1;
        self.held += (move_.0.abs() + move_.1.abs()) / 2.0;
    }

    /// The contribution times the purity, `sum^2 / abs`.
    fn score(&self) -> f64 {
        if self.abs > 0.0 {
            self.sum * self.sum / self.abs
        } else {
            0.0
        }
    }

    fn purity(&self) -> f64 {
        if self.abs > 0.0 {
            self.sum.abs() / self.abs
        } else {
            1.0
        }
    }

    /// How much of what the segment held changed: unitless, so it compares segments of any size.
    fn lift(&self) -> f64 {
        if self.held > 0.0 {
            (self.after - self.before).abs() / self.held
        } else {
            0.0
        }
    }
}

type Table = HashMap<u64, Tally, BuildHasherDefault<Identity>>;

/// A child is taken over its parent when it carries this share of the parent's score ...
const DRILL_SHARE: f64 = 0.6;
/// ... and moved this much more in proportion to what it held.
const DRILL_LIFT: f64 = 1.25;
/// A segment with fewer constraints stands for one with more when it carries the same change,
/// within this share of it ...
const SAME_CHANGE: f64 = 0.05;
/// ... and the rows it adds are few (the rows it holds grow by less than this share), or it moved as
/// much in proportion (this share of the lift of the segment with more constraints).
const ADDED_MASS: f64 = 0.05;
const LIFT_KEPT: f64 = 0.95;
/// A segment is a container, to be looked inside, when it holds more than this share of the rows
/// that are left.
const CONTAINER: f64 = 0.5;

#[derive(Clone, Copy)]
struct Candidate {
    subset: u32,
    key: u64,
    score: f64,
    lift: f64,
    depth: u32,
}

/// Every set of at most `depth` dimensions out of `n`, as bit masks, the smaller sets first.
fn subsets(n: usize, depth: usize) -> Vec<u32> {
    let mut all: Vec<u32> = (1u32..(1 << n.min(31)))
        .filter(|m| (m.count_ones() as usize) <= depth)
        .collect();
    all.sort_by_key(|m| (m.count_ones(), *m));
    all
}

/// The strides that pack the codes of the dimensions in `subset` into one number, or `None` when
/// they do not fit in 64 bits.
fn strides(dims: &[Dimension], subset: u32) -> Option<Vec<(usize, u64)>> {
    let mut out = Vec::new();
    let mut stride = 1u64;
    for (d, dim) in dims.iter().enumerate() {
        if subset >> d & 1 == 1 {
            out.push((d, stride));
            stride = stride.checked_mul(dim.dictionary.len().max(1) as u64)?;
        }
    }
    Some(out)
}

fn best_of(
    dims: &[Dimension],
    shares: &[f64],
    moves: &[(f64, f64)],
    active: &[u32],
    subset: u32,
    sign: f64,
) -> Option<Candidate> {
    let packing = strides(dims, subset)?;
    let mut table = Table::default();
    for &cell in active {
        let c = cell as usize;
        let key: u64 = packing
            .iter()
            .map(|&(d, s)| u64::from(dims[d].codes[c]) * s)
            .sum();
        table.entry(key).or_default().add(shares[c], moves[c]);
    }
    let mut best: Option<Candidate> = None;
    for (key, t) in table {
        if t.abs <= 0.0 {
            continue;
        }
        // Segments that move against the change are explanations too, but a segment that works
        // with it is taken first, so a tie goes to the one in the change's direction.
        let score = t.score() * if t.sum * sign >= 0.0 { 1.0 } else { 0.999 };
        let lift = t.lift();
        let candidate = Candidate {
            subset,
            key,
            score,
            lift,
            depth: subset.count_ones(),
        };
        if best.is_none_or(|b| score > b.score || (score == b.score && key < b.key)) {
            best = Some(candidate);
        }
    }
    best
}

fn holds(dims: &[Dimension], fixed: &[(usize, u32)], cell: u32) -> bool {
    fixed
        .iter()
        .all(|&(d, code)| dims[d].codes[cell as usize] == code)
}

fn tally_of(shares: &[f64], moves: &[(f64, f64)], cells: impl Iterator<Item = u32>) -> Tally {
    let mut t = Tally::default();
    for c in cells {
        t.add(shares[c as usize], moves[c as usize]);
    }
    t
}

/// Refine a chosen segment: drill into the part of it that carries most of it and moved more in
/// proportion, then drop every constraint that does not change what it holds.
fn refine(
    dims: &[Dimension],
    shares: &[f64],
    moves: &[(f64, f64)],
    active: &[u32],
    mut fixed: Vec<(usize, u32)>,
    max_depth: usize,
) -> Vec<(usize, u32)> {
    let everything = tally_of(shares, moves, active.iter().copied());
    while fixed.len() < max_depth {
        let inside: Vec<u32> = active
            .iter()
            .copied()
            .filter(|&c| holds(dims, &fixed, c))
            .collect();
        let whole = tally_of(shares, moves, inside.iter().copied());
        // Only a segment that holds most of the rows left is a container; a part of the table that
        // moved is the cause itself, and a part of it that carries most of its fall is not more so.
        if whole.held < CONTAINER * everything.held {
            break;
        }
        let mut best: Option<((usize, u32), Tally)> = None;
        for d in (0..dims.len()).filter(|d| fixed.iter().all(|&(f, _)| f != *d)) {
            let mut table: HashMap<u32, Tally> = HashMap::new();
            for &c in &inside {
                table
                    .entry(dims[d].codes[c as usize])
                    .or_default()
                    .add(shares[c as usize], moves[c as usize]);
            }
            for (code, t) in table {
                let better = best.as_ref().is_none_or(|((bd, bc), b)| {
                    t.score() > b.score() || (t.score() == b.score() && (d, code) < (*bd, *bc))
                });
                if better {
                    best = Some(((d, code), t));
                }
            }
        }
        match best {
            Some((pair, child))
                if child.score() >= DRILL_SHARE * whole.score()
                    && child.lift() > DRILL_LIFT * whole.lift() =>
            {
                fixed.push(pair);
            }
            _ => break,
        }
    }
    if fixed.len() > 1 {
        let full = tally_of(
            shares,
            moves,
            active.iter().copied().filter(|&c| holds(dims, &fixed, c)),
        );
        let mut masks: Vec<u32> = (1..(1u32 << fixed.len()) - 1).collect();
        masks.sort_by_key(|m| (m.count_ones(), *m));
        for mask in masks {
            let kept: Vec<(usize, u32)> = fixed
                .iter()
                .enumerate()
                .filter(|(i, _)| mask >> i & 1 == 1)
                .map(|(_, &p)| p)
                .collect();
            let t = tally_of(
                shares,
                moves,
                active.iter().copied().filter(|&c| holds(dims, &kept, c)),
            );
            if (t.sum - full.sum).abs() <= SAME_CHANGE * full.sum.abs()
                && t.purity() >= full.purity() - SAME_CHANGE
                && (t.held <= (1.0 + ADDED_MASS) * full.held || t.lift() >= LIFT_KEPT * full.lift())
            {
                return kept;
            }
        }
    }
    fixed
}

/// Search the lattice of `dims` for the segments that explain `shares`, the change each cell
/// contributes. `moves` is each cell's first factor in the two periods, which only breaks ties.
pub fn search(
    dims: &[Dimension],
    shares: &[f64],
    moves: &[(f64, f64)],
    options: &Options,
) -> Search {
    let start = Instant::now();
    let gross: f64 = shares.iter().map(|s| s.abs()).sum();
    let total: f64 = shares.iter().sum();
    let mut result = Search::default();
    if shares.is_empty() || dims.is_empty() {
        return result;
    }
    let sign = if total < 0.0 { -1.0 } else { 1.0 };
    let order = subsets(dims.len(), options.max_depth.max(1));
    let mut active: Vec<u32> = (0..shares.len() as u32).collect();
    let mut explained = 0.0f64;
    let threads = options.threads.clamp(1, 8);
    while result.found.len() < options.max_segments && !active.is_empty() {
        let mut candidates: Vec<Candidate> = Vec::new();
        let mut scored = 0u64;
        let mut stopped = false;
        std::thread::scope(|scope| {
            let handles: Vec<_> = (0..threads)
                .map(|t| {
                    let (order, active) = (&order, &active);
                    scope.spawn(move || {
                        let mut mine = Vec::new();
                        let mut count = 0u64;
                        let mut cut = false;
                        for (i, &subset) in order.iter().enumerate() {
                            if i % threads != t {
                                continue;
                            }
                            if start.elapsed() > options.budget {
                                cut = true;
                                break;
                            }
                            if let Some(c) = best_of(dims, shares, moves, active, subset, sign) {
                                mine.push(c);
                            }
                            count += 1;
                        }
                        (mine, count, cut)
                    })
                })
                .collect();
            for handle in handles {
                if let Ok((mine, count, cut)) = handle.join() {
                    candidates.extend(mine);
                    scored += count;
                    stopped |= cut;
                }
            }
        });
        result.scored += scored;
        result.cut_short |= stopped;
        let Some(top) = candidates.iter().map(|c| c.score).reduce(f64::max) else {
            break;
        };
        if top <= 1e-12 * gross.max(1e-300) {
            break;
        }
        // The least specific segment that is nearly as good as the best.
        let near: Vec<&Candidate> = candidates
            .iter()
            .filter(|c| c.score >= 0.95 * top)
            .collect();
        let lift = near.iter().map(|c| c.lift).fold(0.0, f64::max);
        let Some(pick) = near
            .into_iter()
            .filter(|c| c.lift >= LIFT_KEPT * lift)
            .min_by(|x, y| {
                x.depth
                    .cmp(&y.depth)
                    .then(y.lift.total_cmp(&x.lift))
                    .then(y.score.total_cmp(&x.score))
                    .then(x.subset.cmp(&y.subset))
                    .then(x.key.cmp(&y.key))
            })
            .copied()
        else {
            break;
        };
        let Some(packing) = strides(dims, pick.subset) else {
            break;
        };
        let fixed: Vec<(usize, u32)> = packing
            .iter()
            .map(|&(d, s)| {
                (
                    d,
                    ((pick.key / s) % dims[d].dictionary.len().max(1) as u64) as u32,
                )
            })
            .collect();
        let fixed = refine(
            dims,
            shares,
            moves,
            &active,
            fixed,
            options.max_depth.max(1),
        );
        let (mut cells, mut kept) = (Vec::new(), Vec::with_capacity(active.len()));
        for &cell in &active {
            if fixed
                .iter()
                .all(|&(d, code)| dims[d].codes[cell as usize] == code)
            {
                cells.push(cell);
            } else {
                kept.push(cell);
            }
        }
        let abs: f64 = cells.iter().map(|&c| shares[c as usize].abs()).sum();
        let contribution: f64 = cells.iter().map(|&c| shares[c as usize]).sum();
        explained += contribution.abs();
        result.found.push(Found {
            fixed,
            cells,
            contribution,
            purity: if abs > 0.0 {
                contribution.abs() / abs
            } else {
                1.0
            },
        });
        active = kept;
        if gross > 0.0 && explained / gross >= options.target {
            break;
        }
        if result.cut_short {
            break;
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    fn dim(name: &str, values: &[&str], codes: Vec<u32>) -> Dimension {
        Dimension {
            name: name.into(),
            codes,
            dictionary: values.iter().map(|v| Some((*v).to_string())).collect(),
        }
    }

    #[test]
    fn the_segment_that_holds_the_change_is_found_first() {
        // Cells: (method, status). Only gift_card moved, in both statuses.
        let method = dim("method", &["card", "gift_card"], vec![0, 0, 1, 1]);
        let status = dim("status", &["ok", "late"], vec![0, 1, 0, 1]);
        let shares = [0.0, 0.0, -4.0, -2.0];
        let found = search(
            &[method, status],
            &shares,
            &[(1.0, 1.0); 4],
            &Options::default(),
        );
        assert_eq!(found.found[0].fixed, vec![(0, 1)]);
        assert_eq!(found.found[0].contribution, -6.0);
        assert_eq!(found.found.len(), 1);
    }

    #[test]
    fn a_segment_of_mixed_moves_does_not_beat_a_pure_one() {
        let region = dim("region", &["n", "s"], vec![0, 0, 1, 1]);
        let tier = dim("tier", &["a", "b"], vec![0, 1, 0, 1]);
        // North: +10 and -10 (net 0); south: +1 and +1.
        let found = search(
            &[region, tier],
            &[10.0, -10.0, 1.0, 1.0],
            &[(10.0, 10.0); 4],
            &Options::default(),
        );
        // The north as a whole nets to nothing, so it is not taken while it mixes ups and downs:
        // the first segment is the pure one that holds the +10 and a +1, and every segment is pure.
        assert_eq!(found.found[0].fixed, vec![(1, 0)]);
        assert_eq!(found.found[0].contribution, 11.0);
        assert!(found.found.iter().all(|f| f.purity > 0.99));
    }

    #[test]
    fn the_largest_cause_is_found_before_small_segments_that_fell_to_nothing() {
        // Six segments of -10 that each fell to nothing, and one of -100 that fell by a tenth.
        let names: Vec<String> = (0..7).map(|i| format!("v{i}")).collect();
        let values: Vec<&str> = names.iter().map(String::as_str).collect();
        let kind = dim("kind", &values, (0..7).collect());
        let mut shares = vec![-10.0; 6];
        shares.push(-100.0);
        let mut moves = vec![(10.0, 0.0); 6];
        moves.push((1000.0, 900.0));
        let found = search(&[kind], &shares, &moves, &Options::default());
        assert_eq!(found.found[0].fixed, vec![(0, 6)]);
        assert_eq!(found.found[0].contribution, -100.0);
    }

    #[test]
    fn the_search_stops_on_the_gross_movement_not_on_a_net_share_that_can_pass_one() {
        // Cells +1, +10 and -4 net to +7; the +10 alone is 143% of that, which says nothing.
        let kind = dim("kind", &["a", "b", "c"], vec![0, 1, 2]);
        let found = search(
            &[kind],
            &[1.0, 10.0, -4.0],
            &[(1.0, 2.0), (1.0, 11.0), (5.0, 1.0)],
            &Options::default(),
        );
        let contributions: Vec<f64> = found.found.iter().map(|f| f.contribution).collect();
        assert_eq!(contributions, vec![10.0, -4.0]);
    }

    #[test]
    fn the_cause_is_named_not_the_status_that_contains_it() {
        // Every change is in completed orders, so "completed" holds all of it; inside, the gift cards
        // fell to nothing and the coupons halved. The causes are the answer, not the container.
        let status = dim("status", &["completed", "shipped"], vec![0, 0, 0, 1, 1, 1]);
        let method = dim(
            "method",
            &["gift", "card", "coupon"],
            vec![0, 1, 2, 0, 1, 2],
        );
        let shares = [-29.0, 0.0, -8.5, 0.0, 0.0, 0.0];
        let moves = [
            (100.0, 71.0),
            (200.0, 200.0),
            (50.0, 41.5),
            (3.0, 3.0),
            (20.0, 20.0),
            (2.0, 2.0),
        ];
        let found = search(&[status, method], &shares, &moves, &Options::default());
        assert_eq!(found.found[0].fixed, vec![(1, 0)]);
        assert_eq!(found.found[0].contribution, -29.0);
        assert_eq!(found.found[1].fixed, vec![(1, 2)]);
        assert_eq!(found.found[1].contribution, -8.5);
    }

    #[test]
    fn the_region_that_fell_is_named_not_the_method_most_of_its_fall_is_in() {
        // Only the EU fell: its cards by 420 and its cash by 80. The EU is a third of the rows, so it
        // is no container, and "card" (the same 420, with the US cards that did not move) is not
        // what changed.
        let region = dim("region", &["EU", "US"], vec![0, 0, 1, 1]);
        let method = dim("method", &["card", "cash"], vec![0, 1, 0, 1]);
        let shares = [-420.0, -80.0, 0.0, 0.0];
        let moves = [
            (600.0, 180.0),
            (2000.0, 1920.0),
            (1000.0, 1000.0),
            (3000.0, 3000.0),
        ];
        let found = search(&[region, method], &shares, &moves, &Options::default());
        assert_eq!(found.found[0].fixed, vec![(0, 0)]);
        assert_eq!(found.found[0].contribution, -500.0);
        assert_eq!(found.found.len(), 1);
    }

    #[test]
    fn a_constraint_that_leaves_out_rows_that_did_not_move_is_kept() {
        // Web coupon payments halved; the store ones with the same coupon did not move. The coupon
        // alone holds the same change, but also the store rows, and moves less in proportion.
        let channel = dim("channel", &["web", "store"], vec![0, 0, 1, 1]);
        let coupon = dim("coupon", &["SAVE10", "none"], vec![0, 1, 0, 1]);
        let shares = [-50.0, 0.0, 0.0, 0.0];
        let moves = [
            (100.0, 50.0),
            (400.0, 400.0),
            (100.0, 100.0),
            (400.0, 400.0),
        ];
        let found = search(&[channel, coupon], &shares, &moves, &Options::default());
        assert_eq!(found.found[0].fixed, vec![(0, 0), (1, 0)]);
    }

    #[test]
    fn a_constraint_that_only_leaves_out_a_few_rows_is_dropped() {
        // The gift cards fell inside completed orders; one returned order paid by gift card did not.
        let status = dim("status", &["completed", "returned"], vec![0, 0, 1, 1]);
        let method = dim("method", &["gift", "card"], vec![0, 1, 0, 1]);
        let shares = [-40.0, 0.0, 0.0, 0.0];
        let moves = [(100.0, 60.0), (900.0, 900.0), (1.0, 1.0), (9.0, 9.0)];
        let found = search(&[status, method], &shares, &moves, &Options::default());
        assert_eq!(found.found[0].fixed, vec![(1, 0)]);
    }

    #[test]
    fn the_empty_search_finds_nothing() {
        assert!(search(&[], &[], &[], &Options::default()).found.is_empty());
    }

    #[test]
    fn an_exhausted_budget_cuts_the_search_short_and_says_so() {
        let d = dim("d", &["x", "y"], vec![0, 1]);
        let options = Options {
            budget: Duration::ZERO,
            ..Options::default()
        };
        std::thread::sleep(Duration::from_millis(2));
        assert!(search(&[d], &[1.0, 2.0], &[(1.0, 1.0), (2.0, 2.0)], &options).cut_short);
    }

    proptest! {
        #[test]
        fn the_segments_chosen_are_disjoint_and_never_explain_more_than_exists(
            shares in prop::collection::vec(-100i32..100, 8..64),
            seed in 0u32..1000,
        ) {
            let n = shares.len();
            let shares: Vec<f64> = shares.into_iter().map(f64::from).collect();
            let a = dim("a", &["0", "1", "2"], (0..n as u32).map(|i| (i + seed) % 3).collect());
            let b = dim("b", &["0", "1"], (0..n as u32).map(|i| (i / 3 + seed) % 2).collect());
            let moves = vec![(50.0, 50.0); n];
            let found = search(&[a, b], &shares, &moves, &Options { max_segments: 6, target: 1.1, ..Options::default() });
            let mut seen = std::collections::HashSet::new();
            let mut sum = 0.0;
            for f in &found.found {
                for c in &f.cells {
                    prop_assert!(seen.insert(*c));
                }
                let direct: f64 = f.cells.iter().map(|&c| shares[c as usize]).sum();
                prop_assert!((direct - f.contribution).abs() < 1e-9);
                sum += f.contribution;
            }
            // Every cell is in at most one segment, so the residual is the rest, exactly.
            let rest: f64 = (0..n as u32).filter(|c| !seen.contains(c)).map(|c| shares[c as usize]).sum();
            let total: f64 = shares.iter().sum();
            prop_assert!((sum + rest - total).abs() < 1e-9);
        }
    }
}

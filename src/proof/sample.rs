//! The auditor's random sample, and what it proves.
//!
//! The sample is two draws, each a function of the seed, the commitment and the sample size
//! alone, drawn from BLAKE2b in counter mode, so the holder cannot choose them and the auditor
//! can recompute them: leaves chosen uniformly (`indices`), which bound the number of bad
//! leaves, and points chosen uniformly in the total mass (`points`), each landing on the leaf
//! that covers it, which bound the amount that is wrong. The seed is the auditor's, chosen after
//! the commitment was published, and unpredictable to the holder: a holder that can guess the
//! seed can make the leaves it expects to be opened the only honest ones.

use std::collections::HashMap;

use super::Error;
use super::tree::{Hash, digest};

/// The most leaves or points a request may ask for, which bounds what a hostile request can
/// make a holder or an auditor allocate.
pub const MAX_SAMPLE: u64 = 100_000;
/// The shortest and the longest seed.
pub const MIN_SEED: usize = 16;
pub const MAX_SEED: usize = 64;

struct Stream<'a> {
    domain: &'static [u8],
    seed: &'a [u8],
    root: &'a Hash,
    counter: u64,
    buffer: [u8; 32],
    used: usize,
}

impl Stream<'_> {
    fn word(&mut self) -> u64 {
        if self.used == 32 {
            self.buffer = digest(&[
                self.domain,
                &(self.seed.len() as u64).to_be_bytes(),
                self.seed,
                self.root,
                &self.counter.to_be_bytes(),
            ]);
            self.counter += 1;
            self.used = 0;
        }
        let word = u64::from_le_bytes(self.buffer[self.used..self.used + 8].try_into().expect("8"));
        self.used += 8;
        word
    }

    /// A uniform number below `bound`, by rejection, so no residue is more likely than another.
    fn below_wide(&mut self, bound: u128) -> u128 {
        let limit = u128::MAX - (u128::MAX % bound);
        loop {
            let word = (u128::from(self.word()) << 64) | u128::from(self.word());
            if word < limit {
                return word % bound;
            }
        }
    }

    fn below(&mut self, bound: u64) -> u64 {
        let limit = u64::MAX - (u64::MAX % bound);
        loop {
            let word = self.word();
            if word < limit {
                return word % bound;
            }
        }
    }
}

impl<'a> Stream<'a> {
    fn new(domain: &'static [u8], seed: &'a [u8], root: &'a Hash) -> Stream<'a> {
        Stream {
            domain,
            seed,
            root,
            counter: 0,
            buffer: [0; 32],
            used: 32,
        }
    }
}

/// `count` points chosen uniformly and independently in `0..mass`, which may repeat: each is a
/// unit of the total, and the leaf that covers it is the one to open. Empty when the total is 0.
pub fn points(seed: &[u8], root: &Hash, mass: u128, count: u64) -> Vec<u128> {
    if mass == 0 {
        return Vec::new();
    }
    let mut stream = Stream::new(b"konstruct-proof-units\0", seed, root);
    (0..count).map(|_| stream.below_wide(mass)).collect()
}

/// `count` points of `0..mass` at a fixed interval from a start the seed draws: the selection of
/// monetary unit sampling. The interval is `mass / count` (at least 1), the start is uniform below
/// it, and point `k` is `start + k * interval`, so every leaf that weighs at least the interval is
/// covered by a point whatever the start. Empty when the total is 0 or no point is asked for.
pub fn systematic(seed: &[u8], root: &Hash, mass: u128, count: u64) -> Vec<u128> {
    if mass == 0 || count == 0 {
        return Vec::new();
    }
    let interval = (mass / u128::from(count)).max(1);
    let mut stream = Stream::new(b"konstruct-proof-systematic\0", seed, root);
    let start = stream.below_wide(interval);
    (0..u128::from(count))
        .map(|k| start + k * interval)
        .take_while(|point| *point < mass)
        .collect()
}

/// The chance that `draws` independent points of the total all miss a node that states a sum of
/// at least `fraction` of the total mass, as at most `(1 - fraction)^draws`: a node states a sum
/// no larger than its mass, so it states a mass of at least the fraction, and a point lands
/// beneath it with that probability. A lie under such a node is found by every opening beneath it.
///
/// It bounds only what raises a node's magnitude. A node can understate itself (a refund stated
/// as a sum of 0 and a mass of 0) and then no point lands beneath it: only draws of leaves find
/// that. And the fraction is of the committed mass, not of the metric: a pair of rows that
/// cancel, +1e9 and -1e9, adds to the mass and not to the result, which the audit prints as the
/// ratio of the mass to the result.
pub fn units_miss_bound(fraction: f64, draws: u64) -> f64 {
    (1.0 - fraction).powf(draws as f64)
}

/// The `count` distinct leaves of `leaves` that the seed picks, in ascending order; all of them
/// when `count` is not fewer than `leaves`.
pub fn indices(seed: &[u8], root: &Hash, leaves: u64, count: u64) -> Vec<u64> {
    if count >= leaves {
        return (0..leaves).collect();
    }
    let mut stream = Stream::new(b"konstruct-proof-sample\0", seed, root);
    // A partial Fisher-Yates shuffle over the virtual list 0..leaves, holding only the swaps.
    let mut swapped: HashMap<u64, u64> = HashMap::new();
    let mut picked = Vec::with_capacity(count as usize);
    for i in 0..count {
        let j = i + stream.below(leaves - i);
        let at_j = swapped.get(&j).copied().unwrap_or(j);
        let at_i = swapped.get(&i).copied().unwrap_or(i);
        swapped.insert(j, at_i);
        picked.push(at_j);
    }
    picked.sort_unstable();
    picked
}

/// The chance that a sample of `sample` of `leaves` leaves, drawn without replacement, holds
/// none of `bad` bad ones: the hypergeometric probability of a miss.
pub fn miss_probability(leaves: u64, bad: u64, sample: u64) -> f64 {
    if bad == 0 {
        return 1.0;
    }
    if bad > leaves || sample > leaves {
        return 0.0;
    }
    if sample > leaves - bad {
        return 0.0;
    }
    let mut probability = 1.0;
    for i in 0..sample {
        probability *= (leaves - bad - i) as f64 / (leaves - i) as f64;
        if probability == 0.0 {
            break;
        }
    }
    probability
}

/// The smallest sample that finds at least one of `bad` bad leaves in `leaves` with probability
/// at least `confidence`, or None when there are no bad leaves to find.
pub fn sample_size(leaves: u64, bad: u64, confidence: f64) -> Result<Option<u64>, Error> {
    if !(0.0..1.0).contains(&confidence) {
        return Err(Error::new("a confidence is at least 0 and below 1"));
    }
    if bad == 0 || bad > leaves {
        return Ok(None);
    }
    let (mut low, mut high) = (0u64, leaves);
    while low < high {
        let middle = low + (high - low) / 2;
        if 1.0 - miss_probability(leaves, bad, middle) >= confidence {
            high = middle;
        } else {
            low = middle + 1;
        }
    }
    Ok(Some(low))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_sample_is_deterministic_distinct_sorted_and_in_range() {
        let root = [7u8; 32];
        let one = indices(b"seed", &root, 1000, 50);
        assert_eq!(one, indices(b"seed", &root, 1000, 50));
        assert_ne!(one, indices(b"seeds", &root, 1000, 50));
        assert_ne!(one, indices(b"seed", &[8u8; 32], 1000, 50));
        assert_eq!(one.len(), 50);
        assert!(one.windows(2).all(|w| w[0] < w[1]));
        assert!(one.iter().all(|i| *i < 1000));
        assert_eq!(indices(b"s", &root, 5, 9), vec![0, 1, 2, 3, 4]);
        assert_eq!(indices(b"s", &root, 5, 5), vec![0, 1, 2, 3, 4]);
    }

    #[test]
    fn points_are_deterministic_in_range_and_cover_the_total_evenly() {
        let root = [3u8; 32];
        let one = points(b"0123456789abcdef", &root, 1000, 40);
        assert_eq!(one, points(b"0123456789abcdef", &root, 1000, 40));
        assert_ne!(one, points(b"0123456789abcdeg", &root, 1000, 40));
        assert!(one.iter().all(|p| *p < 1000));
        assert!(points(b"s", &root, 0, 5).is_empty());
        let mut halves = [0u32; 2];
        for seed in 0u32..2000 {
            for p in points(&seed.to_be_bytes(), &root, u128::MAX / 2 + 7, 4) {
                halves[usize::from(p >= (u128::MAX / 2 + 7) / 2)] += 1;
            }
        }
        assert!(
            (halves[0] as i32 - halves[1] as i32).abs() < 400,
            "{halves:?}"
        );
    }

    #[test]
    fn systematic_points_are_an_interval_apart_and_cover_every_heavy_leaf() {
        let root = [5u8; 32];
        let one = systematic(b"0123456789abcdef", &root, 1_000, 10);
        assert_eq!(one, systematic(b"0123456789abcdef", &root, 1_000, 10));
        assert_ne!(one, systematic(b"0123456789abcdeg", &root, 1_000, 10));
        assert_eq!(one.len(), 10);
        assert!(one[0] < 100 && one.windows(2).all(|w| w[1] - w[0] == 100));
        assert!(systematic(b"s", &root, 0, 5).is_empty());
        assert!(systematic(b"s", &root, 5, 0).is_empty());
        // More points than units: an interval of one, and no point past the total.
        assert_eq!(systematic(b"s", &root, 3, 9), vec![0, 1, 2]);
    }

    #[test]
    fn the_bound_of_a_draw_by_amount_is_the_fraction_of_the_mass_a_node_states() {
        assert!((units_miss_bound(0.1, 10) - 0.9f64.powi(10)).abs() < 1e-12);
        assert_eq!(units_miss_bound(0.0, 10), 1.0);
    }

    #[test]
    fn the_sample_is_uniform() {
        // Each of 20 leaves is drawn in about 3/20 of samples of 3.
        let root = [1u8; 32];
        let mut hits = [0u32; 20];
        for seed in 0u32..4000 {
            for i in indices(&seed.to_be_bytes(), &root, 20, 3) {
                hits[i as usize] += 1;
            }
        }
        for count in hits {
            assert!((count as f64 - 600.0).abs() < 100.0, "{hits:?}");
        }
    }

    #[test]
    fn the_miss_probability_is_the_hypergeometric_one() {
        // 2 bad among 5, a sample of 2: C(3,2) / C(5,2) = 3/10.
        assert!((miss_probability(5, 2, 2) - 0.3).abs() < 1e-12);
        assert_eq!(miss_probability(5, 0, 2), 1.0);
        assert_eq!(miss_probability(5, 4, 2), 0.0);
        assert_eq!(miss_probability(10, 3, 0), 1.0);
        // At most (1 - k/n)^N.
        let exact = miss_probability(1000, 10, 100);
        assert!(exact <= 0.99f64.powi(100) + 1e-12);
        assert!((exact - 0.346927714792).abs() < 1e-9, "{exact}");
    }

    #[test]
    fn the_sample_size_for_a_confidence_is_the_smallest() {
        let n = sample_size(10_000, 100, 0.95).unwrap().unwrap();
        assert!(1.0 - miss_probability(10_000, 100, n) >= 0.95);
        assert!(1.0 - miss_probability(10_000, 100, n - 1) < 0.95);
        assert_eq!(sample_size(100, 0, 0.9).unwrap(), None);
        assert!(sample_size(100, 1, 1.0).is_err());
    }
}

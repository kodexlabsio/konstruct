//! Joins found in the data: which column's values are contained in which other column's, and
//! which columns look like keys.
//!
//! Each column is read once into a [`Sketch`]: the `k` smallest distinct 64-bit hashes of its
//! normalised values (a bottom-k sketch, the k minimum values estimator), with its row count and,
//! when every value is an integer, their range. A column with fewer than `k` distinct values is
//! kept whole, so its sketch is exact. Candidate pairs are then pruned by value class (integers
//! against integers, text against text), by key-likeness (the referenced column is unique), by
//! cardinality (a column cannot hold more distinct values than the one that contains it), by
//! range, and by a look at a few hashes, before the pairs that remain are compared by
//! [`containment`]: the share of one column's distinct values found in the other, with a 95%
//! interval that is zero-width when both sketches are exact.
//!
//! How containment is estimated: let `tau` be the smaller of the two sketches' largest hashes
//! (nothing, when a sketch holds its column whole). Below `tau` both sketches are complete, and a
//! value's hash is uniform, so the values of the first column hashed below `tau` are a uniform
//! sample of its distinct values; the share of them in the second sketch is the estimate, with the
//! binomial interval of that sample (Wilson's).
//!
//! The values are hashed with the FNV-1a routine of [`crate::fnv`], assembly for each
//! architecture, finished by a mixer that gives every output bit the avalanche FNV-1a lacks.

pub mod csv;
pub mod find;

#[cfg(feature = "python")]
pub(crate) mod python;

use std::borrow::Cow;

use crate::fnv;

/// A sketch holds this many hashes unless asked for another number.
pub const DEFAULT_K: usize = 2048;

/// The hash of a normalised value: FNV-1a over its bytes, then the finaliser of SplitMix64.
#[inline]
pub fn hash_value(bytes: &[u8]) -> u64 {
    let mut h = fnv::hash(fnv::OFFSET_BASIS, bytes);
    h ^= h >> 30;
    h = h.wrapping_mul(0xbf58_476d_1ce4_e5b9);
    h ^= h >> 27;
    h = h.wrapping_mul(0x94d0_49bb_1331_11eb);
    h ^ (h >> 31)
}

/// A value as it is compared: trimmed, and an integer written with a sign, digits and no
/// fraction, whatever it came as (`7`, `+7`, `7.0`, `7.000`, ` 7 `). `None` for an empty value,
/// which is a null. Leading zeros are kept: `007` and `7` are different keys.
pub fn normalise(value: &str) -> Option<Cow<'_, str>> {
    let value = value.trim();
    if value.is_empty() {
        return None;
    }
    let (sign, rest) = match value.as_bytes()[0] {
        b'+' => ("", &value[1..]),
        b'-' => ("-", &value[1..]),
        _ => ("", value),
    };
    let (whole, fraction) = rest.split_once('.').unwrap_or((rest, ""));
    let numeric = !whole.is_empty()
        && whole.bytes().all(|b| b.is_ascii_digit())
        && fraction.bytes().all(|b| b == b'0');
    if !numeric {
        return Some(Cow::Borrowed(value));
    }
    if sign.is_empty() && fraction.is_empty() && value.len() == whole.len() {
        return Some(Cow::Borrowed(value));
    }
    // "-0" is "0".
    let sign = if whole.bytes().all(|b| b == b'0') {
        ""
    } else {
        sign
    };
    Some(Cow::Owned(format!("{sign}{whole}")))
}

/// Whether a normalised value is written as a float with a fraction, a boolean, a date or a time.
fn looks_unjoinable(normal: &str) -> bool {
    let bytes = normal.as_bytes();
    let digits = |s: &[u8]| !s.is_empty() && s.iter().all(u8::is_ascii_digit);
    if normal.eq_ignore_ascii_case("true") || normal.eq_ignore_ascii_case("false") {
        return true;
    }
    if let Some((whole, fraction)) = normal.strip_prefix('-').unwrap_or(normal).split_once('.')
        && digits(whole.as_bytes())
        && digits(fraction.as_bytes())
    {
        return true;
    }
    // 2024-01-31, with a time after it or not.
    let date = bytes.len() >= 10
        && digits(&bytes[..4])
        && bytes[4] == b'-'
        && digits(&bytes[5..7])
        && bytes[7] == b'-'
        && digits(&bytes[8..10])
        && (bytes.len() == 10 || matches!(bytes[10], b' ' | b'T'));
    // 10:00:00
    let time = bytes.len() >= 5 && digits(&bytes[..2]) && bytes[2] == b':' && digits(&bytes[3..5]);
    date || time
}

/// The value as an integer, when it is written as one the same way `normalise` writes it.
fn as_integer(normal: &str) -> Option<i64> {
    let digits = normal.strip_prefix('-').unwrap_or(normal);
    if digits.is_empty()
        || digits.len() > 18
        || !digits.bytes().all(|b| b.is_ascii_digit())
        || (digits.len() > 1 && digits.starts_with('0'))
    {
        return None;
    }
    normal.parse().ok()
}

/// A column's sketch: what is known of its values.
#[derive(Clone, Debug)]
pub struct Sketch {
    k: usize,
    /// The smallest distinct hashes, ascending, at most `k`.
    hashes: Vec<u64>,
    /// Whether any hash was left out: the column has more distinct values than the sketch holds.
    dropped: bool,
    /// The non-null values seen, repeats included.
    rows: u64,
    /// The null values seen.
    nulls: u64,
    /// The values that look like floats, booleans, dates or times: not what a join is made on.
    flagged: u64,
    /// Every value was an integer, so `range` holds the smallest and the largest.
    integers: bool,
    range: (i64, i64),
    /// The source stopped at its row limit, so the column is a prefix of what it holds.
    truncated: bool,
}

impl Sketch {
    /// The sketch of `values`, each a text as a database or a file gives it; an empty one is null.
    pub fn of<'a>(k: usize, values: impl IntoIterator<Item = &'a str>) -> Self {
        let mut builder = Builder::new(k);
        for value in values {
            builder.add(value);
        }
        builder.finish(false)
    }

    /// The most hashes the sketch holds.
    pub fn k(&self) -> usize {
        self.k
    }

    /// The non-null values seen, repeats included.
    pub fn rows(&self) -> u64 {
        self.rows
    }

    /// The null values seen.
    pub fn nulls(&self) -> u64 {
        self.nulls
    }

    /// Whether the sketch holds every distinct value, so counts and containment are exact.
    pub fn is_exact(&self) -> bool {
        !self.dropped
    }

    /// Whether the source ended at its row limit, so what was read is a prefix of the column.
    pub fn is_truncated(&self) -> bool {
        self.truncated
    }

    /// Whether the values are of a kind a join is made on: most are not floats, booleans, dates or
    /// times, which two unrelated columns hold the same values of by chance and which no key is.
    pub fn is_joinable(&self) -> bool {
        self.rows > 0 && self.flagged * 2 <= self.rows
    }

    /// Whether every value is an integer.
    pub fn is_integer(&self) -> bool {
        self.integers && self.rows > 0
    }

    /// The smallest and largest value, for a column of integers.
    pub fn range(&self) -> Option<(i64, i64)> {
        self.is_integer().then_some(self.range)
    }

    /// The largest hash kept, when hashes were left out.
    fn bound(&self) -> Option<u64> {
        if self.dropped {
            self.hashes.last().copied()
        } else {
            None
        }
    }

    /// The hashes kept, ascending.
    pub fn hashes(&self) -> &[u64] {
        &self.hashes
    }

    /// The number of distinct values: exact for an exact sketch, otherwise the estimate
    /// `(k - 1) / (largest hash as a share of the hash space)`, whose relative standard error is
    /// about `1 / sqrt(k - 2)`.
    pub fn distinct(&self) -> f64 {
        if !self.dropped {
            return self.hashes.len() as f64;
        }
        let largest = self.hashes.last().copied().unwrap_or(u64::MAX) as f64;
        (self.hashes.len() as f64 - 1.0) * (18_446_744_073_709_551_616.0 / (largest + 1.0))
    }

    /// The relative standard error of [`Sketch::distinct`]; zero for an exact sketch.
    pub fn distinct_error(&self) -> f64 {
        if self.dropped {
            1.0 / (self.hashes.len() as f64 - 2.0).max(1.0).sqrt()
        } else {
            0.0
        }
    }

    /// Whether no value repeats among the rows read: known only of a column held whole.
    pub fn is_strictly_unique(&self) -> bool {
        !self.dropped && self.rows > 0 && self.hashes.len() as u64 == self.rows
    }

    /// Whether the column is a key candidate: at least `threshold` of its rows are distinct values.
    /// An estimate must clear it with two standard errors to spare, so a column in which seven of
    /// a hundred rows repeat is not one, while a large key whose estimate falls a little under its
    /// rows is.
    pub fn is_unique(&self, threshold: f64) -> bool {
        self.rows > 0 && self.uniqueness() + 2.0 * self.distinct_error() >= threshold
    }

    /// The share of the rows that are distinct values: 1 for a column whose values are all
    /// different.
    pub fn uniqueness(&self) -> f64 {
        if self.rows == 0 {
            0.0
        } else {
            (self.distinct() / self.rows as f64).min(1.0)
        }
    }
}

/// Builds a [`Sketch`] from values in any order.
#[derive(Debug)]
pub struct Builder {
    k: usize,
    buffer: Vec<u64>,
    /// Once hashes have been left out, the largest the sketch can still take.
    ceiling: u64,
    dropped: bool,
    rows: u64,
    nulls: u64,
    flagged: u64,
    integers: bool,
    range: (i64, i64),
}

impl Builder {
    /// A builder of sketches of `k` hashes, at least 16.
    pub fn new(k: usize) -> Self {
        let k = k.max(16);
        Self {
            k,
            buffer: Vec::with_capacity(k.min(4096) * 2),
            ceiling: u64::MAX,
            dropped: false,
            rows: 0,
            nulls: 0,
            flagged: 0,
            integers: true,
            range: (i64::MAX, i64::MIN),
        }
    }

    /// Sorts, removes repeats and keeps the `k` smallest.
    fn compact(&mut self) {
        self.buffer.sort_unstable();
        self.buffer.dedup();
        if self.buffer.len() > self.k {
            self.buffer.truncate(self.k);
            self.dropped = true;
            self.ceiling = self.buffer[self.k - 1];
        }
    }

    /// One value as the source gives it: text, null when empty.
    #[inline]
    pub fn add(&mut self, value: &str) {
        match normalise(value) {
            None => self.nulls += 1,
            Some(normal) => self.add_normal(&normal),
        }
    }

    /// A value the source knows is a float, a boolean, a date or a time, as text.
    pub fn add_flagged(&mut self, value: &str) {
        match normalise(value) {
            None => self.nulls += 1,
            Some(normal) => {
                self.flagged += 1;
                self.add_normal_unflagged(&normal);
            }
        }
    }

    /// An integer, which compares equal to the text of the same integer.
    #[inline]
    pub fn add_integer(&mut self, value: i64) {
        let mut digits = [0u8; 20];
        let mut at = digits.len();
        let mut rest = value.unsigned_abs();
        loop {
            at -= 1;
            digits[at] = b'0' + (rest % 10) as u8;
            rest /= 10;
            if rest == 0 {
                break;
            }
        }
        if value < 0 {
            at -= 1;
            digits[at] = b'-';
        }
        self.rows += 1;
        self.integers_seen(value);
        self.add_hash(hash_value(&digits[at..]));
    }

    /// A null.
    pub fn add_null(&mut self) {
        self.nulls += 1;
    }

    #[inline]
    fn add_normal(&mut self, normal: &str) {
        if looks_unjoinable(normal) {
            self.flagged += 1;
        }
        self.add_normal_unflagged(normal);
    }

    #[inline]
    fn add_normal_unflagged(&mut self, normal: &str) {
        self.rows += 1;
        match as_integer(normal) {
            Some(integer) => self.integers_seen(integer),
            None => self.integers = false,
        }
        self.add_hash(hash_value(normal.as_bytes()));
    }

    #[inline]
    fn integers_seen(&mut self, value: i64) {
        self.range = (self.range.0.min(value), self.range.1.max(value));
    }

    #[inline]
    fn add_hash(&mut self, hash: u64) {
        if hash > self.ceiling {
            self.dropped = true;
            return;
        }
        self.buffer.push(hash);
        if self.buffer.len() >= self.k * 2 {
            self.compact();
        }
    }

    /// The sketch; `truncated` says the source stopped at a row limit.
    pub fn finish(mut self, truncated: bool) -> Sketch {
        self.compact();
        Sketch {
            k: self.k,
            hashes: self.buffer,
            dropped: self.dropped,
            rows: self.rows,
            nulls: self.nulls,
            flagged: self.flagged,
            integers: self.integers,
            range: self.range,
            truncated,
        }
    }
}

/// How much of one column's distinct values another holds.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Containment {
    /// The estimated share, from 0 to 1.
    pub estimate: f64,
    /// The lower and upper ends of a 95% interval (Wilson's, for the sample below); equal to the
    /// estimate when the answer is exact.
    pub low: f64,
    pub high: f64,
    /// The distinct values of the first column the estimate rests on.
    pub sample: u64,
    /// Whether every distinct value of both columns was compared.
    pub exact: bool,
}

impl Containment {
    /// Half the width of the interval: the error the estimate is stated to.
    pub fn error(&self) -> f64 {
        (self.high - self.low) / 2.0
    }
}

/// The 97.5th percentile of the normal distribution.
const Z: f64 = 1.959_963_984_540_054;

/// Wilson's interval for `hits` of `total` at 95%.
fn wilson(hits: u64, total: u64) -> (f64, f64) {
    let n = total as f64;
    let p = hits as f64 / n;
    let z2 = Z * Z;
    let centre = p + z2 / (2.0 * n);
    let spread = Z * (p * (1.0 - p) / n + z2 / (4.0 * n * n)).sqrt();
    let scale = 1.0 + z2 / n;
    (
        ((centre - spread) / scale).max(0.0),
        ((centre + spread) / scale).min(1.0),
    )
}

/// The share of `inner`'s distinct values found in `outer`; `None` when no distinct value of
/// `inner` can be judged: it holds none, or `outer` holds so many that its sketch reaches only
/// hashes below every one of `inner`'s.
pub fn containment(inner: &Sketch, outer: &Sketch) -> Option<Containment> {
    let tau = match (inner.bound(), outer.bound()) {
        (None, None) => u64::MAX,
        (Some(a), None) => a,
        (None, Some(b)) => b,
        (Some(a), Some(b)) => a.min(b),
    };
    let exact = inner.bound().is_none() && outer.bound().is_none();
    let (mut sample, mut hits) = (0u64, 0u64);
    // Both lists are ascending: one pass over `outer`.
    let mut at = 0;
    for &hash in &inner.hashes {
        if hash > tau {
            break;
        }
        sample += 1;
        while at < outer.hashes.len() && outer.hashes[at] < hash {
            at += 1;
        }
        if at < outer.hashes.len() && outer.hashes[at] == hash {
            hits += 1;
        }
    }
    if sample == 0 {
        return None;
    }
    let estimate = hits as f64 / sample as f64;
    let (low, high) = if exact {
        (estimate, estimate)
    } else {
        wilson(hits, sample)
    };
    Some(Containment {
        estimate,
        low,
        high,
        sample,
        exact,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A small deterministic generator, so a failure repeats.
    struct Rng(u64);

    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }
    }

    fn sketch_of(k: usize, values: impl IntoIterator<Item = u64>) -> Sketch {
        let mut builder = Builder::new(k);
        for value in values {
            builder.add(&value.to_string());
        }
        builder.finish(false)
    }

    #[test]
    fn values_are_compared_as_written_by_normalise() {
        for same in ["7", " 7 ", "+7", "7.0", "7.000"] {
            assert_eq!(normalise(same).as_deref(), Some("7"), "{same}");
        }
        assert_eq!(normalise("-0").as_deref(), Some("0"));
        assert_eq!(normalise("-3.0").as_deref(), Some("-3"));
        assert_eq!(normalise("007").as_deref(), Some("007"));
        assert_eq!(normalise("7.5").as_deref(), Some("7.5"));
        assert_eq!(normalise("a-b ").as_deref(), Some("a-b"));
        assert_eq!(normalise("  "), None);
    }

    #[test]
    fn an_integer_and_its_text_are_one_value() {
        let mut builder = Builder::new(64);
        builder.add_integer(-42);
        builder.add_integer(7);
        let from_integers = builder.finish(false);
        let from_text = Sketch::of(64, ["-42", "7.0"]);
        assert_eq!(from_integers.hashes(), from_text.hashes());
        assert_eq!(from_integers.range(), Some((-42, 7)));
        assert_eq!(from_text.range(), Some((-42, 7)));
    }

    #[test]
    fn a_small_column_is_kept_whole_and_counted_exactly() {
        let sketch = Sketch::of(2048, ["a", "b", "a", "", "c", "b"]);
        assert!(sketch.is_exact());
        assert_eq!(sketch.rows(), 5);
        assert_eq!(sketch.nulls(), 1);
        assert_eq!(sketch.distinct(), 3.0);
        assert!(!sketch.is_integer());
    }

    #[test]
    fn the_distinct_estimate_is_within_four_standard_errors() {
        let mut rng = Rng(0x9e37_79b9_7f4a_7c15);
        for trial in 0..60 {
            let n = 5_000 + rng.next() % 200_000;
            let base = rng.next() % 1_000_000_000;
            let sketch = sketch_of(1024, (0..n).map(|i| base + i));
            assert!(!sketch.is_exact());
            let error = (sketch.distinct() - n as f64).abs() / n as f64;
            assert!(
                error < 4.0 * sketch.distinct_error(),
                "trial {trial}: {} against {n}",
                sketch.distinct()
            );
        }
    }

    #[test]
    fn exact_sketches_give_exact_containment() {
        let a = sketch_of(2048, 0..500);
        let b = sketch_of(2048, 250..1000);
        let found = containment(&a, &b).unwrap();
        assert!(found.exact);
        assert_eq!(found.estimate, 0.5);
        assert_eq!(found.error(), 0.0);
        let whole = containment(&sketch_of(2048, 300..400), &b).unwrap();
        assert_eq!(whole.estimate, 1.0);
        assert_eq!(containment(&Sketch::of(16, []), &b), None);
    }

    /// The stated interval holds the exact containment in about 95 of 100 comparisons; here at
    /// least 92 of 100 over random sets of random sizes and overlaps, each side a sketch that
    /// leaves hashes out.
    #[test]
    fn containment_is_within_its_interval_against_exact_sets() {
        let mut rng = Rng(0x1234_5678_9abc_def1);
        let trials = 300;
        let mut covered = 0;
        let mut worst = 0.0f64;
        for _ in 0..trials {
            let inner = 3_000 + rng.next() % 40_000;
            let outer = 3_000 + rng.next() % 80_000;
            let shared_share = (rng.next() % 101) as f64 / 100.0;
            let shared = (inner as f64 * shared_share) as u64;
            // The values of both sets are drawn from one range: the first `shared` of the inner
            // set are in the outer set, the rest are not.
            let salt = rng.next() % 1_000_000;
            let inner_values = (0..inner).map(|i| salt + i);
            let outer_values = (0..shared)
                .map(|i| salt + i)
                .chain((0..outer.saturating_sub(shared)).map(|i| salt + 10_000_000 + i));
            let a = sketch_of(512, inner_values);
            let b = sketch_of(512, outer_values);
            let truth = shared as f64 / inner as f64;
            let found = containment(&a, &b).unwrap();
            if found.low <= truth && truth <= found.high {
                covered += 1;
            }
            worst = worst.max((found.estimate - truth).abs());
        }
        let coverage = covered as f64 / trials as f64;
        assert!(coverage >= 0.92, "coverage {coverage}");
        assert!(worst < 0.2, "worst error {worst}");
    }

    #[test]
    fn a_key_with_every_value_of_a_referring_column_is_found_whole() {
        // A referring column of 200k rows over 10k values, in a key of 100k values.
        let mut rng = Rng(42);
        let key = sketch_of(1024, 0..100_000);
        let referring = sketch_of(1024, (0..200_000).map(|_| rng.next() % 10_000));
        let found = containment(&referring, &key).unwrap();
        assert_eq!(found.estimate, 1.0);
        // The key holds ten times what the sketch does, so about a tenth of the referring
        // column's sketch can be judged: the interval of about a hundred values.
        assert!(found.sample > 50 && found.low > 0.93, "{found:?}");
        assert!(referring.uniqueness() < 0.1 && key.uniqueness() > 0.95);
    }

    #[test]
    fn building_in_any_order_gives_one_sketch() {
        let mut rng = Rng(7);
        let mut values: Vec<u64> = (0..30_000).collect();
        let forward = sketch_of(256, values.iter().copied());
        for i in (1..values.len()).rev() {
            values.swap(i, (rng.next() % (i as u64 + 1)) as usize);
        }
        let shuffled = sketch_of(256, values.iter().copied().chain(values.iter().copied()));
        assert_eq!(forward.hashes(), shuffled.hashes());
        assert_eq!(forward.distinct(), shuffled.distinct());
    }

    #[test]
    fn a_column_with_a_repeat_is_not_strictly_unique_however_few() {
        let values: Vec<String> = (0..1000).map(|i| (i % 985).to_string()).collect();
        let sketch = Sketch::of(2048, values.iter().map(String::as_str));
        assert_eq!((sketch.rows(), sketch.distinct()), (1000, 985.0));
        assert!(!sketch.is_strictly_unique());
        let whole = Sketch::of(2048, ["a", "b", "c"]);
        assert!(whole.is_strictly_unique());
    }

    #[test]
    fn an_estimated_key_is_nearly_unique_and_never_strictly() {
        // 93,000 distinct values in 100,000 rows: seven in a hundred repeat. The estimate cannot
        // tell that from a key at this sketch size, which is why it is never called unique.
        let mut values: Vec<u64> = (0..93_000).collect();
        values.extend(0..7_000);
        let sketch = sketch_of(2048, values);
        assert!(!sketch.is_strictly_unique());
        let key = sketch_of(2048, 0..100_000);
        assert!(key.is_unique(0.98));
        assert!(!key.is_strictly_unique());
    }

    #[test]
    fn floats_booleans_and_dates_are_not_joinable() {
        let floats = Sketch::of(64, ["1.5", "2.25", "3.75"]);
        let flags = Sketch::of(64, ["true", "FALSE", "true"]);
        let dates = Sketch::of(64, ["2024-01-02", "2024-01-03 10:00:00"]);
        let ids = Sketch::of(64, ["1", "2", "3"]);
        let codes = Sketch::of(64, ["a1", "b2"]);
        assert!(!floats.is_joinable() && !flags.is_joinable() && !dates.is_joinable());
        assert!(ids.is_joinable() && codes.is_joinable());
        let mut builder = Builder::new(64);
        builder.add_flagged("2024-01-01");
        assert!(!builder.finish(false).is_joinable());
    }
}

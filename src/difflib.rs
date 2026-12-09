//! Python's `difflib.SequenceMatcher.ratio` and `difflib.get_close_matches`, with the same
//! results: a name that is close to what someone typed is found by the longest matching blocks of
//! the two, as `konstruct.analysis.query.suggest` always found it.
//!
//! The matcher is difflib's with no junk function and with `autojunk` on: when the sequence it
//! indexes (`b`) has 200 elements or more, an element that makes up more than 1% of it is left out
//! of the index, though blocks still grow through it. Ties between equally long blocks go to the
//! earliest in `a`, then the earliest in `b`, as difflib's do.

use crate::fnv::FnvHashMap;
use crate::keys;

/// The elements of a name: its code points, as Python's `difflib` sees a string. A name is a key
/// of the indexes ([`keys`]), in which a lone surrogate is two characters; here it is one element,
/// the code point it stands for.
fn symbols(text: &str) -> Vec<u32> {
    let mut symbols = Vec::with_capacity(text.len());
    symbols_into(text, &mut symbols);
    symbols
}

fn symbols_into(text: &str, into: &mut Vec<u32>) {
    if !keys::holds_escape(text) {
        into.extend(text.chars().map(u32::from));
        return;
    }
    let mut characters = text.chars().peekable();
    while let Some(character) = characters.next() {
        if character == keys::ESCAPE
            && let Some(point) = characters
                .peek()
                .and_then(|&next| keys::escaped_point(next))
        {
            characters.next();
            into.push(point);
        } else {
            into.push(u32::from(character));
        }
    }
}

/// The sequence `b`, indexed for matching against any number of sequences `a`.
pub struct Matcher {
    b: Vec<u32>,
    /// For each element still indexed, where it is in `b`, in order.
    positions: FnvHashMap<u32, Vec<usize>>,
    /// How many times each element is in `b`, popular ones too.
    counts: FnvHashMap<u32, usize>,
    /// The counts of the ASCII elements, to answer for a sequence of them without a map.
    ascii: [u32; 128],
}

impl Matcher {
    pub fn new(b: &str) -> Self {
        let b = symbols(b);
        let mut positions: FnvHashMap<u32, Vec<usize>> = FnvHashMap::default();
        for (index, &element) in b.iter().enumerate() {
            positions.entry(element).or_default().push(index);
        }
        let counts: FnvHashMap<u32, usize> = positions
            .iter()
            .map(|(&element, at)| (element, at.len()))
            .collect();
        let mut ascii = [0; 128];
        for (&element, &count) in &counts {
            if element < 128 {
                ascii[element as usize] = u32::try_from(count).unwrap_or(u32::MAX);
            }
        }
        if b.len() >= 200 {
            let popular = b.len() / 100 + 1;
            positions.retain(|_, at| at.len() <= popular);
        }
        Self {
            b,
            positions,
            counts,
            ascii,
        }
    }

    /// The longest block `a[i..i + k] == b[j..j + k]` within `a[alo..ahi]` and `b[blo..bhi]`:
    /// `(i, j, k)`.
    fn longest(
        &self,
        a: &[u32],
        (alo, ahi): (usize, usize),
        (blo, bhi): (usize, usize),
        scratch: &mut Scratch,
    ) -> (usize, usize, usize) {
        let (mut best_i, mut best_j, mut best_size) = (alo, blo, 0);
        let Scratch {
            before,
            now,
            before_set,
            now_set,
        } = scratch;
        for (i, element) in a.iter().enumerate().take(ahi).skip(alo) {
            if let Some(at) = self.positions.get(element) {
                for &j in at {
                    if j < blo {
                        continue;
                    }
                    if j >= bhi {
                        break;
                    }
                    let size = if j > 0 { before[j - 1] } else { 0 } + 1;
                    now[j] = size;
                    now_set.push(j);
                    if size > best_size {
                        best_i = i + 1 - size;
                        best_j = j + 1 - size;
                        best_size = size;
                    }
                }
            }
            for &j in before_set.iter() {
                before[j] = 0;
            }
            before_set.clear();
            std::mem::swap(before, now);
            std::mem::swap(before_set, now_set);
        }
        for &j in before_set.iter() {
            before[j] = 0;
        }
        before_set.clear();
        while best_i > alo && best_j > blo && a[best_i - 1] == self.b[best_j - 1] {
            best_i -= 1;
            best_j -= 1;
            best_size += 1;
        }
        while best_i + best_size < ahi
            && best_j + best_size < bhi
            && a[best_i + best_size] == self.b[best_j + best_size]
        {
            best_size += 1;
        }
        (best_i, best_j, best_size)
    }

    /// How many elements of `a` are in matching blocks with `b`.
    fn matches(&self, a: &[u32], scratch: &mut Scratch) -> usize {
        let mut total = 0;
        let mut queue = vec![((0, a.len()), (0, self.b.len()))];
        while let Some(((alo, ahi), (blo, bhi))) = queue.pop() {
            let (i, j, k) = self.longest(a, (alo, ahi), (blo, bhi), scratch);
            if k > 0 {
                total += k;
                if alo < i && blo < j {
                    queue.push(((alo, i), (blo, j)));
                }
                if i + k < ahi && j + k < bhi {
                    queue.push(((i + k, ahi), (j + k, bhi)));
                }
            }
        }
        total
    }

    fn quotient(&self, a: &[u32], matches: usize) -> f64 {
        let length = a.len() + self.b.len();
        if length == 0 {
            1.0
        } else {
            2.0 * matches as f64 / length as f64
        }
    }

    /// An upper bound on the ratio of `a` from the lengths alone.
    fn real_quick_ratio(&self, a: &[u32]) -> f64 {
        self.quotient(a, a.len().min(self.b.len()))
    }

    /// An upper bound on the ratio of `a` from the elements the two share.
    fn quick_ratio(&self, a: &[u32]) -> f64 {
        let mut matches = 0;
        if a.iter().all(|&element| element < 128) {
            let mut available = self.ascii;
            for &element in a {
                let left = &mut available[element as usize];
                if *left > 0 {
                    *left -= 1;
                    matches += 1;
                }
            }
        } else {
            let mut available: FnvHashMap<u32, usize> = FnvHashMap::default();
            for element in a {
                let left = available
                    .entry(*element)
                    .or_insert_with(|| self.counts.get(element).copied().unwrap_or(0));
                if *left > 0 {
                    *left -= 1;
                    matches += 1;
                }
            }
        }
        self.quotient(a, matches)
    }

    /// `SequenceMatcher(None, a, b).ratio()`, `a` being what is asked of the matcher.
    pub fn ratio(&self, a: &str) -> f64 {
        let a = symbols(a);
        let mut scratch = Scratch::new(self.b.len());
        self.quotient(&a, self.matches(&a, &mut scratch))
    }
}

/// The rows `longest` fills in: the lengths of the blocks ending at each position of `b` in the
/// row of `a` before and in this one, and which positions are set, to clear them in time
/// proportional to what was set.
struct Scratch {
    before: Vec<usize>,
    now: Vec<usize>,
    before_set: Vec<usize>,
    now_set: Vec<usize>,
}

impl Scratch {
    fn new(length: usize) -> Self {
        Self {
            before: vec![0; length],
            now: vec![0; length],
            before_set: Vec::new(),
            now_set: Vec::new(),
        }
    }
}

/// `SequenceMatcher(None, a, b).ratio()`.
pub fn ratio(a: &str, b: &str) -> f64 {
    Matcher::new(b).ratio(a)
}

/// The indexes into `possibilities` of the (at most `n`) that match `word` best, best first, as
/// `difflib.get_close_matches(word, possibilities, n, cutoff)` returns them: those whose ratio
/// is at least `cutoff`, the greatest ratio first and, of equal ratios, the greatest string.
pub fn close_matches(word: &str, possibilities: &[&str], n: usize, cutoff: f64) -> Vec<usize> {
    let matcher = Matcher::new(word);
    let mut scratch = Scratch::new(matcher.b.len());
    let mut a: Vec<u32> = Vec::new();
    let mut found: Vec<(f64, usize)> = Vec::new();
    for (index, possibility) in possibilities.iter().enumerate() {
        a.clear();
        symbols_into(possibility, &mut a);
        if matcher.real_quick_ratio(&a) >= cutoff && matcher.quick_ratio(&a) >= cutoff {
            let score = matcher.quotient(&a, matcher.matches(&a, &mut scratch));
            if score >= cutoff {
                found.push((score, index));
            }
        }
    }
    found.sort_by(|x, y| {
        y.0.total_cmp(&x.0)
            .then_with(|| possibilities[y.1].cmp(possibilities[x.1]))
    });
    found.into_iter().take(n).map(|(_, index)| index).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_ratio_is_difflibs() {
        // Values Python's difflib gives.
        assert_eq!(ratio("abcd", "bcde"), 0.75);
        assert_eq!(ratio("", ""), 1.0);
        assert_eq!(ratio("a", ""), 0.0);
        assert!((ratio("custmers.amout", "customers.amount") - 0.9333333333333333).abs() < 1e-15);
        assert_eq!(ratio("private", "pirate"), 2.0 * 5.0 / 13.0);
    }

    #[test]
    fn a_lone_surrogate_is_one_element_as_python_counts_it() {
        // U+DCFF is lone in Python; as a key it is U+D7FF then U+F0500.
        let escaped = "ab\u{D7FF}\u{F0500}";
        assert_eq!(symbols(escaped), [97, 98, 0xDCFF]);
        assert_eq!(ratio(escaped, escaped), 1.0);
        assert_eq!(ratio(escaped, "abc"), 2.0 * 2.0 / 6.0);
    }

    #[test]
    fn close_matches_are_those_difflib_finds() {
        let words = ["ape", "apple", "peach", "puppy"];
        let found: Vec<&str> = close_matches("appel", &words, 3, 0.6)
            .into_iter()
            .map(|i| words[i])
            .collect();
        assert_eq!(found, ["apple", "ape"]);
    }

    #[test]
    fn of_equal_ratios_the_greater_string_comes_first() {
        let words = ["ab", "ac", "ad"];
        let found: Vec<&str> = close_matches("a", &words, 3, 0.6)
            .into_iter()
            .map(|i| words[i])
            .collect();
        assert_eq!(found, ["ad", "ac", "ab"]);
    }

    #[test]
    fn a_long_sequence_leaves_its_popular_elements_out_of_the_index() {
        // 250 elements, 'x' makes up all but five of them: with autojunk it is not indexed, so
        // the only blocks found are the ones of the other letters, and then grown through 'x'.
        let b = format!("{}abcde", "x".repeat(245));
        let a = format!("abcde{}", "x".repeat(10));
        let matcher = Matcher::new(&b);
        let direct = matcher.matches(&symbols(&a), &mut Scratch::new(matcher.b.len()));
        assert_eq!(direct, 5);
    }
}

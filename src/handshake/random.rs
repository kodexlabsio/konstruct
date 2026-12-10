//! Randomness from the operating system, and what is made of it: secret scalars, nonces and the
//! shuffle that makes a list's order say nothing.

use curve25519_dalek::scalar::Scalar;
use zeroize::Zeroizing;

use super::Error;

/// Fills `buf` from the operating system's generator.
///
/// # Errors
///
/// [`Error::Random`] when the system gives none; the handshake stops rather than use less.
pub fn fill(buf: &mut [u8]) -> Result<(), Error> {
    getrandom::fill(buf).map_err(|e| Error::Random(format!("the system gave no random bytes: {e}")))
}

/// A uniform non-zero scalar: 512 random bits reduced, so the bias is 2^-259.
pub fn scalar() -> Result<Zeroizing<Scalar>, Error> {
    loop {
        let mut wide = Zeroizing::new([0u8; 64]);
        fill(&mut *wide)?;
        let s = Scalar::from_bytes_mod_order_wide(&wide);
        if s != Scalar::ZERO {
            return Ok(Zeroizing::new(s));
        }
    }
}

/// A source of unbiased numbers below a bound, drawn from the system in blocks.
pub struct Draws {
    buf: [u8; 4096],
    pos: usize,
}

impl Draws {
    pub fn new() -> Self {
        Draws {
            buf: [0; 4096],
            pos: 4096,
        }
    }

    fn next_u64(&mut self) -> Result<u64, Error> {
        if self.pos + 8 > self.buf.len() {
            fill(&mut self.buf)?;
            self.pos = 0;
        }
        let mut word = [0u8; 8];
        word.copy_from_slice(&self.buf[self.pos..self.pos + 8]);
        self.pos += 8;
        Ok(u64::from_le_bytes(word))
    }

    /// A uniform number in `0..bound` by Lemire's method, which rejects what would bias it.
    pub fn below(&mut self, bound: u64) -> Result<u64, Error> {
        debug_assert!(bound > 0);
        let mut product = u128::from(self.next_u64()?) * u128::from(bound);
        if (product as u64) < bound {
            let threshold = bound.wrapping_neg() % bound;
            while (product as u64) < threshold {
                product = u128::from(self.next_u64()?) * u128::from(bound);
            }
        }
        Ok((product >> 64) as u64)
    }
}

impl Default for Draws {
    fn default() -> Self {
        Self::new()
    }
}

/// A uniformly random order of `0..n` (Fisher-Yates), so that applying it to lists hides the order
/// rows came in.
pub fn permutation(n: usize) -> Result<Vec<u32>, Error> {
    let mut order: Vec<u32> =
        (0..u32::try_from(n).map_err(|_| Error::TooLarge("set too large".into()))?).collect();
    let mut draws = Draws::new();
    for i in (1..order.len()).rev() {
        let j = draws.below(i as u64 + 1)? as usize;
        order.swap(i, j);
    }
    Ok(order)
}

/// `items` in the order `order` gives: the element at `order[i]` goes to position `i`.
pub fn apply<T: Copy>(items: &[T], order: &[u32]) -> Vec<T> {
    order.iter().map(|&i| items[i as usize]).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scalars_are_not_repeated_or_zero() {
        let a = scalar().unwrap();
        let b = scalar().unwrap();
        assert_ne!(a, b);
        assert_ne!(*a, Scalar::ZERO);
    }

    #[test]
    fn below_stays_in_range_and_covers_it() {
        let mut draws = Draws::new();
        let mut seen = [false; 7];
        for _ in 0..2000 {
            let n = draws.below(7).unwrap();
            assert!(n < 7);
            seen[n as usize] = true;
        }
        assert!(seen.iter().all(|&s| s));
        assert_eq!(draws.below(1).unwrap(), 0);
    }

    #[test]
    fn a_permutation_holds_each_index_once_and_moves_them() {
        let order = permutation(1000).unwrap();
        let mut sorted = order.clone();
        sorted.sort_unstable();
        assert_eq!(sorted, (0..1000).collect::<Vec<u32>>());
        assert_ne!(
            order, sorted,
            "1000 items shuffled to their own order has probability 1/1000!"
        );
        assert_eq!(permutation(0).unwrap(), Vec::<u32>::new());
        assert_eq!(permutation(1).unwrap(), vec![0]);
    }

    #[test]
    fn every_position_is_reached_by_every_item() {
        // Six items land in each of six places about equally often.
        let mut counts = [[0u32; 6]; 6];
        for _ in 0..6000 {
            for (place, &item) in permutation(6).unwrap().iter().enumerate() {
                counts[item as usize][place] += 1;
            }
        }
        for row in counts {
            for count in row {
                assert!((700..1300).contains(&count), "{count}");
            }
        }
    }
}

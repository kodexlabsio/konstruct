//! A counter-based generator: the value for row `i` of a stream is a hash of the stream's key
//! and `i`, so any row can be drawn alone, in any order, on any thread, and the same seed gives
//! the same twin however many threads built it.
//!
//! The hash is the SplitMix64 finaliser, which passes BigCrush as the output function of
//! SplitMix64's counter; each stream's key comes from the seed, the table and the column.

const GOLDEN: u64 = 0x9E37_79B9_7F4A_7C15;
const UNIT: f64 = 1.0 / ((1u64 << 53) as f64);

/// The SplitMix64 output function.
#[inline]
pub(crate) fn mix(mut z: u64) -> u64 {
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

/// `seed` folded with the bytes of `text`.
pub(crate) fn fold(seed: u64, text: &str) -> u64 {
    text.bytes().fold(mix(seed ^ GOLDEN), |h, b| {
        mix(h.wrapping_add(u64::from(b)).wrapping_mul(GOLDEN | 1))
    })
}

/// One column's source of randomness, or one purpose within it.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Stream(u64);

impl Stream {
    pub(crate) fn new(seed: u64, table: &str, column: &str) -> Self {
        Stream(mix(fold(fold(seed, table), column)))
    }

    /// An independent stream for another purpose within the same column (nulls, say).
    pub(crate) fn purpose(self, tag: u64) -> Self {
        Stream(mix(self.0 ^ tag.wrapping_mul(GOLDEN)))
    }

    #[inline]
    pub(crate) fn bits(self, i: u64) -> u64 {
        mix(self.0.wrapping_add(i.wrapping_mul(GOLDEN)))
    }

    /// Uniform in `[0, 1)`.
    #[inline]
    pub(crate) fn unit(self, i: u64) -> f64 {
        (self.bits(i) >> 11) as f64 * UNIT
    }

    /// Uniform in `(0, 1)`, never zero, for a logarithm.
    #[inline]
    pub(crate) fn open_unit(self, i: u64) -> f64 {
        ((self.bits(i) >> 11) as f64 + 0.5) * UNIT
    }

    /// Uniform in `0..n`, without modulo bias worth the name (the 128-bit multiply's).
    #[inline]
    pub(crate) fn below(self, i: u64, n: u64) -> u64 {
        ((u128::from(self.bits(i)) * u128::from(n)) >> 64) as u64
    }

    /// Standard normal by Box-Muller from two draws.
    #[inline]
    pub(crate) fn normal(self, i: u64) -> f64 {
        let a = self.open_unit(i.wrapping_mul(2));
        let b = self.unit(i.wrapping_mul(2).wrapping_add(1));
        (-2.0 * a.ln()).sqrt() * (std::f64::consts::TAU * b).cos()
    }

    /// Laplace noise of scale `b`, by the inverse of its distribution function.
    pub(crate) fn laplace(self, i: u64, b: f64) -> f64 {
        let u = self.open_unit(i) - 0.5;
        -b * u.signum() * (1.0 - 2.0 * u.abs()).ln()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_same_key_and_row_give_the_same_bits() {
        let a = Stream::new(7, "orders", "id");
        let b = Stream::new(7, "orders", "id");
        assert_eq!(a.bits(12), b.bits(12));
        assert_ne!(a.bits(12), a.bits(13));
    }

    #[test]
    fn another_seed_table_or_column_is_another_stream() {
        let base = Stream::new(7, "orders", "id").bits(0);
        assert_ne!(base, Stream::new(8, "orders", "id").bits(0));
        assert_ne!(base, Stream::new(7, "payments", "id").bits(0));
        assert_ne!(base, Stream::new(7, "orders", "amount").bits(0));
        assert_ne!(base, Stream::new(7, "orders", "id").purpose(1).bits(0));
    }

    #[test]
    fn units_stay_in_range_and_average_a_half() {
        let s = Stream::new(1, "t", "c");
        let n = 200_000;
        let mut sum = 0.0;
        for i in 0..n {
            let u = s.unit(i);
            assert!((0.0..1.0).contains(&u));
            let o = s.open_unit(i);
            assert!(o > 0.0 && o < 1.0);
            sum += u;
        }
        assert!((sum / n as f64 - 0.5).abs() < 0.005);
    }

    #[test]
    fn below_covers_its_range_evenly() {
        let s = Stream::new(3, "t", "c");
        let mut counts = [0u32; 10];
        for i in 0..100_000 {
            counts[s.below(i, 10) as usize] += 1;
        }
        assert!(
            counts.iter().all(|&c| (9_000..11_000).contains(&c)),
            "{counts:?}"
        );
    }

    #[test]
    fn normals_have_unit_mean_and_variance() {
        let s = Stream::new(5, "t", "c");
        let n = 200_000u64;
        let draws: Vec<f64> = (0..n).map(|i| s.normal(i)).collect();
        let mean = draws.iter().sum::<f64>() / n as f64;
        let var = draws.iter().map(|x| (x - mean).powi(2)).sum::<f64>() / n as f64;
        assert!(mean.abs() < 0.01, "mean {mean}");
        assert!((var - 1.0).abs() < 0.02, "variance {var}");
    }

    #[test]
    fn laplace_noise_has_the_mean_absolute_deviation_of_its_scale() {
        let s = Stream::new(9, "t", "c");
        let n = 200_000u64;
        let mad = (0..n).map(|i| s.laplace(i, 2.0).abs()).sum::<f64>() / n as f64;
        assert!((mad - 2.0).abs() < 0.05, "mean absolute deviation {mad}");
    }
}

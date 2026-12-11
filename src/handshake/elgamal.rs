//! Additive ElGamal on ristretto255, so the starter can add the values of the shared identifiers
//! without seeing any of them.
//!
//! A value `v` is encrypted under the answerer's public key `Y = y*G` as `(r*G, v*G + r*Y)`.
//! Adding ciphertexts adds the values. Reading a sum back is a discrete logarithm of `v*G`, which
//! is only feasible for a small `v`, so a total is bounded by [`MAX_SUM`] (2^40 - 1, of whatever
//! unit the values are in) and found by baby-step giant-step in about a second.
//!
//! The answerer checks its own total against the bound before it encrypts anything, so a total
//! that cannot be read back is refused up front and never fails afterwards.

use std::collections::HashMap;

use curve25519_dalek::constants::{RISTRETTO_BASEPOINT_POINT, RISTRETTO_BASEPOINT_TABLE};
use curve25519_dalek::ristretto::RistrettoPoint;
use curve25519_dalek::scalar::Scalar;
use zeroize::Zeroizing;

use super::group::{Limits, decode, encode_doubled, halve, par_chunks};
use super::{Error, random};

/// The largest total a sum may reach: 2^40 - 1 of the values' unit.
pub const MAX_SUM: u64 = (1 << 40) - 1;
const BOUND_BITS: u32 = 40;

fn lookup_key(encoded_double: &[u8; 32]) -> u64 {
    let mut word = [0u8; 8];
    word.copy_from_slice(&encoded_double[..8]);
    u64::from_le_bytes(word)
}

/// A key pair: the secret scalar and the public point's encoding.
pub fn keygen() -> Result<(Zeroizing<Scalar>, [u8; 32]), Error> {
    let secret = random::scalar()?;
    let public = (RISTRETTO_BASEPOINT_TABLE * &*secret).compress().to_bytes();
    Ok((secret, public))
}

/// The two halves of a list of ciphertexts, each a list of points.
pub type Ciphertexts = (Vec<[u8; 32]>, Vec<[u8; 32]>);

/// Each value encrypted under `public`, as two lists of points, with a fresh randomness for each.
pub fn encrypt_all(
    public: &RistrettoPoint,
    values: &[u64],
    limits: &Limits,
) -> Result<Ciphertexts, Error> {
    let half = halve();
    let pairs = par_chunks(values.len(), limits, |range| {
        // The randomness opens every ciphertext it made, so each copy of it is cleared once used.
        let mut randomness = Zeroizing::new(vec![0u8; range.len() * 64]);
        random::fill(&mut randomness)?;
        let mut first = Vec::with_capacity(range.len());
        let mut second = Vec::with_capacity(range.len());
        let mut wide = Zeroizing::new([0u8; 64]);
        for (slot, i) in range.enumerate() {
            wide.copy_from_slice(&randomness[slot * 64..slot * 64 + 64]);
            let r = Zeroizing::new(Scalar::from_bytes_mod_order_wide(&wide));
            first.push(RISTRETTO_BASEPOINT_TABLE * &*r);
            let mut mask = *r * public;
            if values[i] != 0 {
                mask += RISTRETTO_BASEPOINT_TABLE * &(Scalar::from(values[i]) * half);
            }
            second.push(mask);
        }
        // The batch encodes doubles: `r` above is half the randomness, `v/2*G` half the value.
        let a = encode_doubled(&first);
        let b = encode_doubled(&second);
        Ok(a.into_iter().zip(b).collect())
    })?;
    Ok(pairs.into_iter().unzip())
}

/// The sum of the ciphertexts at `chosen`, made fresh with new randomness so that it cannot be
/// matched to the ciphertexts it came from.
pub fn sum_chosen(
    public: &RistrettoPoint,
    first: &[[u8; 32]],
    second: &[[u8; 32]],
    chosen: &[usize],
    limits: &Limits,
) -> Result<([u8; 32], [u8; 32]), Error> {
    let partial = par_chunks(chosen.len(), limits, |range| {
        let mut a = RistrettoPoint::default();
        let mut b = RistrettoPoint::default();
        for &i in &chosen[range] {
            a += decode(&first[i], "the ciphertexts", i)?;
            b += decode(&second[i], "the ciphertexts", i)?;
        }
        Ok(vec![(a, b)])
    })?;
    let (mut a, mut b) = partial.into_iter().fold(
        (RistrettoPoint::default(), RistrettoPoint::default()),
        |(a, b), (x, y)| (a + x, b + y),
    );
    let fresh = random::scalar()?;
    a += RISTRETTO_BASEPOINT_TABLE * &fresh;
    b += *fresh * public;
    Ok((a.compress().to_bytes(), b.compress().to_bytes()))
}

/// The value inside a ciphertext, which must be at most `2^bits - 1`.
fn decrypt_within(
    secret: &Scalar,
    first: &[u8; 32],
    second: &[u8; 32],
    bits: u32,
    limits: &Limits,
) -> Result<u64, Error> {
    let a = decode(first, "the sum", 0)?;
    let b = decode_allowing_identity(second)?;
    let target = b - secret * a;
    let baby_bits = bits.div_ceil(2);
    let baby = 1usize << baby_bits;
    let giant = 1usize << (bits - baby_bits);

    // The baby steps: j*G for j below 2^baby_bits, by their encodings' first bytes.
    let parts = par_chunks(baby, limits, |range| {
        let mut points = Vec::with_capacity(range.len());
        let mut at = Scalar::from(range.start as u64) * RISTRETTO_BASEPOINT_POINT;
        for _ in range.clone() {
            points.push(at);
            at += RISTRETTO_BASEPOINT_POINT;
        }
        Ok(range
            .zip(encode_doubled(&points))
            .map(|(j, key)| (lookup_key(&key), j as u32))
            .collect())
    })?;
    let table: HashMap<u64, u32> = parts.into_iter().collect();

    // The giant steps: target - i*(baby*G), looking for a baby step.
    let stride = Scalar::from(baby as u64) * RISTRETTO_BASEPOINT_POINT;
    let found = par_chunks(giant, limits, |range| {
        let mut points = Vec::with_capacity(range.len());
        let mut at = target - Scalar::from(range.start as u64) * stride;
        for _ in range.clone() {
            points.push(at);
            at -= stride;
        }
        let mut hits = Vec::new();
        for (i, key) in range.zip(encode_doubled(&points)) {
            if let Some(&j) = table.get(&lookup_key(&key)) {
                let value = (i as u64) * (baby as u64) + u64::from(j);
                // A prefix of eight bytes can collide; the value must reproduce the target.
                if Scalar::from(value) * RISTRETTO_BASEPOINT_POINT == target {
                    hits.push(value);
                }
            }
        }
        Ok(hits)
    })?;
    found.into_iter().next().ok_or_else(|| {
        Error::Bound(
            "the sum is outside what the ciphertexts can carry (or the receipt was altered)".into(),
        )
    })
}

/// A point that may be the identity: a sum that is zero decrypts to it.
fn decode_allowing_identity(bytes: &[u8; 32]) -> Result<RistrettoPoint, Error> {
    if bytes == &[0u8; 32] {
        return Ok(RistrettoPoint::default());
    }
    decode(bytes, "the sum", 1)
}

/// The total a ciphertext holds, if it is at most [`MAX_SUM`].
///
/// # Errors
///
/// [`Error::Bound`] when it is not, or the ciphertext was not made by the answerer's key.
pub fn decrypt(
    secret: &Scalar,
    first: &[u8; 32],
    second: &[u8; 32],
    limits: &Limits,
) -> Result<u64, Error> {
    decrypt_within(secret, first, second, BOUND_BITS, limits)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::handshake::group::Deadline;

    fn limits() -> Limits {
        Limits {
            deadline: Deadline::after(120),
            threads: 2,
        }
    }

    fn public(secret: &Scalar) -> RistrettoPoint {
        RISTRETTO_BASEPOINT_TABLE * secret
    }

    #[test]
    fn a_sum_of_chosen_ciphertexts_decrypts_to_the_sum_of_their_values() {
        let (secret, public_bytes) = keygen().unwrap();
        let y = decode(&public_bytes, "key", 0).unwrap();
        let values = [5u64, 0, 1_000, 77, 123_456, 0, 9];
        let (a, b) = encrypt_all(&y, &values, &limits()).unwrap();
        let chosen = [0usize, 2, 3, 4];
        let (sa, sb) = sum_chosen(&y, &a, &b, &chosen, &limits()).unwrap();
        let sum = decrypt_within(&secret, &sa, &sb, 20, &limits()).unwrap();
        assert_eq!(sum, 5 + 1_000 + 77 + 123_456);
    }

    #[test]
    fn an_empty_choice_and_all_zeros_decrypt_to_zero() {
        let (secret, public_bytes) = keygen().unwrap();
        let y = decode(&public_bytes, "key", 0).unwrap();
        let (a, b) = encrypt_all(&y, &[0, 0, 0], &limits()).unwrap();
        let (sa, sb) = sum_chosen(&y, &a, &b, &[], &limits()).unwrap();
        assert_eq!(decrypt_within(&secret, &sa, &sb, 16, &limits()).unwrap(), 0);
        let (sa, sb) = sum_chosen(&y, &a, &b, &[0, 1, 2], &limits()).unwrap();
        assert_eq!(decrypt_within(&secret, &sa, &sb, 16, &limits()).unwrap(), 0);
    }

    #[test]
    fn the_largest_value_the_bound_allows_decrypts_and_one_more_does_not() {
        let secret = random::scalar().unwrap();
        let y = public(&secret);
        let bits = 16;
        let (a, b) = encrypt_all(&y, &[(1 << bits) - 1, 1 << bits], &limits()).unwrap();
        let one = sum_chosen(&y, &a, &b, &[0], &limits()).unwrap();
        assert_eq!(
            decrypt_within(&secret, &one.0, &one.1, bits, &limits()).unwrap(),
            (1 << bits) - 1
        );
        let over = sum_chosen(&y, &a, &b, &[1], &limits()).unwrap();
        assert!(matches!(
            decrypt_within(&secret, &over.0, &over.1, bits, &limits()),
            Err(Error::Bound(_))
        ));
    }

    #[test]
    fn a_wrong_key_does_not_decrypt() {
        let (_, public_bytes) = keygen().unwrap();
        let y = decode(&public_bytes, "key", 0).unwrap();
        let (a, b) = encrypt_all(&y, &[42], &limits()).unwrap();
        let (sa, sb) = sum_chosen(&y, &a, &b, &[0], &limits()).unwrap();
        let other = random::scalar().unwrap();
        assert!(decrypt_within(&other, &sa, &sb, 12, &limits()).is_err());
    }

    #[test]
    fn a_ciphertext_alone_is_not_equal_to_its_resummed_form() {
        // The sum is made fresh: a sum of one ciphertext is not that ciphertext.
        let (_, public_bytes) = keygen().unwrap();
        let y = decode(&public_bytes, "key", 0).unwrap();
        let (a, b) = encrypt_all(&y, &[42], &limits()).unwrap();
        let (sa, sb) = sum_chosen(&y, &a, &b, &[0], &limits()).unwrap();
        assert_ne!(sa, a[0]);
        assert_ne!(sb, b[0]);
    }

    #[test]
    fn two_encryptions_of_one_value_differ() {
        let (_, public_bytes) = keygen().unwrap();
        let y = decode(&public_bytes, "key", 0).unwrap();
        let (a, b) = encrypt_all(&y, &[7, 7], &limits()).unwrap();
        assert_ne!(a[0], a[1]);
        assert_ne!(b[0], b[1]);
    }

    #[test]
    fn a_hostile_ciphertext_is_refused_not_decoded_into_a_panic() {
        let (_, public_bytes) = keygen().unwrap();
        let y = decode(&public_bytes, "key", 0).unwrap();
        let (a, mut b) = encrypt_all(&y, &[1, 2], &limits()).unwrap();
        b[1] = [0xff; 32];
        assert!(matches!(
            sum_chosen(&y, &a, &b, &[0, 1], &limits()),
            Err(Error::InvalidPoint(_))
        ));
    }
}

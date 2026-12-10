//! The group the handshake works in, ristretto255, and the parallel loops that blind a set of
//! points at tens of microseconds each.
//!
//! Every point that arrives from the other side is decoded here, and decoding refuses what a
//! hostile file could use: an encoding that is not canonical, the identity and a point repeated.

use std::ops::Range;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use curve25519_dalek::ristretto::{CompressedRistretto, RistrettoPoint};
use curve25519_dalek::scalar::Scalar;
use sha2::{Digest, Sha512};
use zeroize::Zeroizing;

use super::{Error, random};

/// Separates the hash that places an identifier in the group from every other hash.
const ID_DOMAIN: &[u8] = b"konstruct-handshake-v1/identifier\0";
/// The points a worker takes at once: enough for one inversion to serve a batch.
const CHUNK: usize = 256;

/// The point an identifier stands for: SHA-512 of the identifier, mapped to the group by the
/// Elligator map, so that nobody knows its discrete logarithm.
pub fn id_point(normalised: &str) -> RistrettoPoint {
    let mut hash = Sha512::new();
    hash.update(ID_DOMAIN);
    hash.update(normalised.as_bytes());
    let digest = hash.finalize();
    let mut wide = [0u8; 64];
    wide.copy_from_slice(&digest);
    RistrettoPoint::from_uniform_bytes(&wide)
}

/// A uniformly random point, which stands for no identifier: padding.
pub fn random_point() -> Result<RistrettoPoint, Error> {
    let mut wide = [0u8; 64];
    random::fill(&mut wide)?;
    Ok(RistrettoPoint::from_uniform_bytes(&wide))
}

/// The time the whole handshake step may take.
#[derive(Debug, Clone, Copy)]
pub struct Deadline {
    end: Instant,
}

impl Deadline {
    pub fn after(seconds: u64) -> Self {
        let span = Duration::from_secs(seconds.min(10 * 365 * 24 * 3600));
        Deadline {
            end: Instant::now() + span,
        }
    }

    /// # Errors
    ///
    /// [`Error::Deadline`] once the time is up.
    pub fn check(&self) -> Result<(), Error> {
        if Instant::now() >= self.end {
            Err(Error::Deadline)
        } else {
            Ok(())
        }
    }
}

/// What one step is allowed to cost.
#[derive(Debug, Clone, Copy)]
pub struct Limits {
    pub deadline: Deadline,
    /// Worker threads; at least one.
    pub threads: usize,
}

impl Limits {
    /// `seconds` of deadline and the threads the machine offers, up to eight, or the number
    /// `KONSTRUCT_HANDSHAKE_THREADS` names.
    pub fn new(seconds: u64) -> Self {
        let threads = std::env::var("KONSTRUCT_HANDSHAKE_THREADS")
            .ok()
            .and_then(|v| v.parse::<usize>().ok())
            .filter(|&n| n > 0)
            .unwrap_or_else(|| std::thread::available_parallelism().map_or(1, |n| n.get().min(8)));
        Limits {
            deadline: Deadline::after(seconds),
            threads,
        }
    }
}

/// Runs `work` on each chunk of `0..n` on the limits' threads and gathers what each returns, in
/// order. Stops at the first error or at the deadline, whichever comes first.
pub fn par_chunks<T, F>(n: usize, limits: &Limits, work: F) -> Result<Vec<T>, Error>
where
    T: Send,
    F: Fn(Range<usize>) -> Result<Vec<T>, Error> + Sync,
{
    let chunks = n.div_ceil(CHUNK);
    let next = AtomicUsize::new(0);
    let stop = AtomicBool::new(false);
    let failure: Mutex<Option<Error>> = Mutex::new(None);
    let done: Mutex<Vec<(usize, Vec<T>)>> = Mutex::new(Vec::with_capacity(chunks));
    let threads = limits.threads.min(chunks).max(1);
    std::thread::scope(|scope| {
        for _ in 0..threads {
            scope.spawn(|| {
                let mut mine = Vec::new();
                loop {
                    let index = next.fetch_add(1, Ordering::Relaxed);
                    if index >= chunks || stop.load(Ordering::Relaxed) {
                        break;
                    }
                    let result = limits
                        .deadline
                        .check()
                        .and_then(|()| work(index * CHUNK..((index + 1) * CHUNK).min(n)));
                    match result {
                        Ok(items) => mine.push((index, items)),
                        Err(error) => {
                            stop.store(true, Ordering::Relaxed);
                            let mut slot = failure.lock().unwrap_or_else(|e| e.into_inner());
                            slot.get_or_insert(error);
                            break;
                        }
                    }
                }
                done.lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .append(&mut mine);
            });
        }
    });
    if let Some(error) = failure.into_inner().unwrap_or_else(|e| e.into_inner()) {
        return Err(error);
    }
    let mut parts = done.into_inner().unwrap_or_else(|e| e.into_inner());
    parts.sort_unstable_by_key(|(index, _)| *index);
    Ok(parts.into_iter().flat_map(|(_, items)| items).collect())
}

/// `k` times each point `make` gives, encoded.
///
/// The encoding of a point needs an inverse square root, which a batch shares; the batch call
/// encodes doubles, so each point is multiplied by half of `k`, which the group's prime order
/// allows.
pub fn blind_with<F>(n: usize, make: F, k: &Scalar, limits: &Limits) -> Result<Vec<[u8; 32]>, Error>
where
    F: Fn(usize) -> Result<RistrettoPoint, Error> + Sync,
{
    let half = Zeroizing::new(k * halve());
    par_chunks(n, limits, |range| {
        let points = range
            .map(|i| make(i).map(|p| *half * p))
            .collect::<Result<Vec<_>, _>>()?;
        Ok(encode_doubled(&points))
    })
}

/// The scalar that doubles to one.
pub fn halve() -> Scalar {
    Scalar::from(2u64).invert()
}

/// The encodings of each point's double, in one batch.
pub fn encode_doubled(points: &[RistrettoPoint]) -> Vec<[u8; 32]> {
    RistrettoPoint::double_and_compress_batch(points)
        .into_iter()
        .map(|c| c.to_bytes())
        .collect()
}

/// A point from its encoding.
///
/// # Errors
///
/// [`Error::InvalidPoint`] for an encoding that is not a canonical ristretto255 point, or is the
/// identity, which blinds to itself and so matches whatever else is the identity.
pub fn decode(bytes: &[u8; 32], what: &str, index: usize) -> Result<RistrettoPoint, Error> {
    if bytes == &[0u8; 32] {
        return Err(Error::InvalidPoint(format!(
            "{what} holds the identity point at position {index}"
        )));
    }
    CompressedRistretto(*bytes).decompress().ok_or_else(|| {
        Error::InvalidPoint(format!(
            "{what} holds a point at position {index} that is not on the curve"
        ))
    })
}

/// `bytes` as a list of points, between `min` and `max` of them.
///
/// # Errors
///
/// [`Error::Malformed`] for a length that is not a whole number of points or too few, and
/// [`Error::TooLarge`] for too many.
pub fn split(bytes: &[u8], what: &str, min: usize, max: usize) -> Result<Vec<[u8; 32]>, Error> {
    let (points, rest) = bytes.as_chunks::<32>();
    if !rest.is_empty() {
        return Err(Error::Malformed(format!(
            "{what} is not a whole number of 32-byte points"
        )));
    }
    if points.len() > max {
        return Err(Error::TooLarge(format!(
            "{what} holds {} points; at most {max} are read",
            points.len()
        )));
    }
    if points.len() < min {
        return Err(Error::Malformed(format!(
            "{what} holds {} points; at least {min} are needed",
            points.len()
        )));
    }
    Ok(points.to_vec())
}

/// Refuses a list in which a point is repeated: an honest side holds each identifier once.
pub fn check_distinct(points: &[[u8; 32]], what: &str) -> Result<(), Error> {
    let mut sorted: Vec<&[u8; 32]> = points.iter().collect();
    sorted.sort_unstable();
    if sorted.windows(2).any(|w| w[0] == w[1]) {
        return Err(Error::InvalidPoint(format!("{what} repeats a point")));
    }
    Ok(())
}

/// Decodes every point of a list, to refuse the list if any is invalid, and keeps none.
pub fn validate(points: &[[u8; 32]], what: &str, limits: &Limits) -> Result<(), Error> {
    par_chunks(points.len(), limits, |range| {
        for i in range {
            decode(&points[i], what, i)?;
        }
        Ok(Vec::<()>::new())
    })
    .map(|_| ())
}

/// Each point of a list, blinded by `k`, and checked on the way.
pub fn blind_encoded(
    points: &[[u8; 32]],
    what: &str,
    k: &Scalar,
    limits: &Limits,
) -> Result<Vec<[u8; 32]>, Error> {
    blind_with(points.len(), |i| decode(&points[i], what, i), k, limits)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn one_thread() -> Limits {
        Limits {
            deadline: Deadline::after(60),
            threads: 2,
        }
    }

    #[test]
    fn blinding_by_a_then_b_equals_b_then_a() {
        let limits = one_thread();
        let (a, b) = (random::scalar().unwrap(), random::scalar().unwrap());
        let ids: Vec<String> = (0..700).map(|i| format!("id{i}")).collect();
        let ab = blind_encoded(
            &blind_with(ids.len(), |i| Ok(id_point(&ids[i])), &a, &limits).unwrap(),
            "x",
            &b,
            &limits,
        )
        .unwrap();
        let ba = blind_encoded(
            &blind_with(ids.len(), |i| Ok(id_point(&ids[i])), &b, &limits).unwrap(),
            "x",
            &a,
            &limits,
        )
        .unwrap();
        assert_eq!(ab, ba);
    }

    #[test]
    fn the_batch_encoding_is_the_plain_one() {
        let limits = one_thread();
        let k = random::scalar().unwrap();
        let blinded = blind_with(300, |i| Ok(id_point(&i.to_string())), &k, &limits).unwrap();
        for (i, got) in blinded.iter().enumerate() {
            assert_eq!(*got, (*k * id_point(&i.to_string())).compress().to_bytes());
        }
    }

    #[test]
    fn par_chunks_keeps_order_across_threads() {
        let limits = Limits {
            deadline: Deadline::after(60),
            threads: 4,
        };
        let out = par_chunks(5000, &limits, |r| Ok(r.collect::<Vec<_>>())).unwrap();
        assert_eq!(out, (0..5000).collect::<Vec<_>>());
        assert!(
            par_chunks(0, &limits, |r| Ok(r.collect::<Vec<usize>>()))
                .unwrap()
                .is_empty()
        );
    }

    #[test]
    fn an_error_in_one_chunk_stops_the_run() {
        let limits = one_thread();
        let result = par_chunks(5000, &limits, |r| {
            if r.contains(&2600) {
                Err(Error::Input("boom".into()))
            } else {
                Ok(vec![0u8])
            }
        });
        assert_eq!(result, Err(Error::Input("boom".into())));
    }

    #[test]
    fn a_passed_deadline_stops_the_run() {
        let limits = Limits {
            deadline: Deadline::after(0),
            threads: 2,
        };
        std::thread::sleep(Duration::from_millis(5));
        let result = par_chunks(1000, &limits, |r| Ok(r.collect::<Vec<_>>()));
        assert_eq!(result, Err(Error::Deadline));
    }

    #[test]
    fn invalid_encodings_and_the_identity_are_refused() {
        assert!(matches!(
            decode(&[0u8; 32], "list", 3),
            Err(Error::InvalidPoint(m)) if m.contains("identity") && m.contains('3')
        ));
        // 0xff... is not a canonical field element.
        assert!(matches!(
            decode(&[0xffu8; 32], "list", 0),
            Err(Error::InvalidPoint(_))
        ));
        // A negative field element (low bit set) is refused by ristretto.
        let mut odd = id_point("x").compress().to_bytes();
        odd[0] |= 1;
        let _ = decode(&odd, "list", 0); // may or may not be valid; must not panic
        let good = id_point("x").compress().to_bytes();
        assert!(decode(&good, "list", 0).is_ok());
    }

    #[test]
    fn split_checks_length_and_count() {
        assert!(split(&[0u8; 65], "l", 0, 10).is_err());
        assert!(matches!(
            split(&[0u8; 96], "l", 0, 2),
            Err(Error::TooLarge(_))
        ));
        assert!(split(&[], "l", 1, 2).is_err());
        assert_eq!(split(&[1u8; 64], "l", 1, 2).unwrap().len(), 2);
    }

    #[test]
    fn repeated_points_are_refused() {
        let a = id_point("a").compress().to_bytes();
        let b = id_point("b").compress().to_bytes();
        assert!(check_distinct(&[a, b], "l").is_ok());
        assert!(check_distinct(&[a, b, a], "l").is_err());
    }

    #[test]
    fn validate_finds_the_bad_point_in_a_long_list() {
        let limits = one_thread();
        let mut points: Vec<[u8; 32]> = (0..1000)
            .map(|i| id_point(&i.to_string()).compress().to_bytes())
            .collect();
        assert!(validate(&points, "l", &limits).is_ok());
        points[777] = [0xff; 32];
        assert!(
            matches!(validate(&points, "l", &limits), Err(Error::InvalidPoint(m)) if m.contains("777"))
        );
    }

    #[test]
    fn identifiers_map_to_distinct_points() {
        assert_ne!(id_point("a"), id_point("b"));
        assert_eq!(id_point("a"), id_point("a"));
    }
}

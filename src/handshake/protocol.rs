//! The three steps: start, answer and finish, over the files of [`super::wire`].
//!
//! Each step takes what it reads as bytes and gives the text of the files to write, so the steps
//! are tested without a disk and the caller decides where files go. Time is a parameter for the
//! same reason.

use std::collections::{BTreeMap, HashMap};

use curve25519_dalek::scalar::Scalar;
use zeroize::Zeroizing;

use super::elgamal::{self, MAX_SUM};
use super::group::{
    self, Limits, blind_encoded, blind_with, check_distinct, id_point, random_point, validate,
};
use super::normalise::Normaliser;
use super::state::{Role, State};
use super::wire::{Answer, Offer, Receipt, SumPart, check_definition};
use super::{CLOCK_SKEW, Error, MAX_SET, MAX_VALIDITY, hex, random, sha256_hex};

/// Rows as the warehouse or a file gave them: the identifiers and, for a sum, a value for each in
/// whole units of the metric's smallest denomination.
#[derive(Debug, Clone, Default)]
pub struct Rows {
    pub keys: Vec<String>,
    pub values: Option<Vec<i64>>,
}

/// What reading the rows made of them.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Stats {
    /// Rows given.
    pub rows: u64,
    /// Rows left out: an empty identifier, or one not of the kind (an email without an `@`).
    pub dropped: u64,
    /// Distinct identifiers after normalising.
    pub distinct: u64,
    /// The size of the list in the file: `distinct` rounded up to the padding bucket.
    pub padded: u64,
}

/// Distinct normalised identifiers, each with its value summed over the rows that share it.
#[derive(Debug, Clone)]
pub struct Prepared {
    pub ids: Vec<String>,
    pub values: Option<Vec<u64>>,
    pub stats: Stats,
}

fn clean(text: &str, what: &str) -> Result<(), Error> {
    if text.is_empty() || text.len() > 128 || !crate::handshake::wire::shown_as_written(text) {
        return Err(Error::Input(format!(
            "{what} must be 1 to 128 characters with no control or invisible formatting characters"
        )));
    }
    Ok(())
}

fn padded(n: usize, pad: u64) -> Result<usize, Error> {
    if pad == 0 || pad > MAX_SET as u64 {
        return Err(Error::Input(format!(
            "--pad must be between 1 and {MAX_SET}"
        )));
    }
    let pad = pad as usize;
    let size = n.div_ceil(pad) * pad;
    if size > MAX_SET {
        return Err(Error::TooLarge(format!(
            "{n} identifiers padded to buckets of {pad} make {size}; at most {MAX_SET} are exchanged"
        )));
    }
    Ok(size)
}

/// Normalises the rows, drops what is not an identifier, and merges rows that share one.
///
/// # Errors
///
/// [`Error::Input`] for no identifiers, a negative value or values that do not match the keys;
/// [`Error::Bound`] for a total past [`MAX_SUM`]; [`Error::TooLarge`] for too many identifiers.
pub fn prepare(rows: &Rows, normaliser: &Normaliser, pad: u64) -> Result<Prepared, Error> {
    if let Some(values) = &rows.values
        && values.len() != rows.keys.len()
    {
        return Err(Error::Input(
            "there is not one value for each identifier".into(),
        ));
    }
    let mut merged: HashMap<String, u64> = HashMap::with_capacity(rows.keys.len().min(1 << 22));
    let mut dropped = 0u64;
    for (i, raw) in rows.keys.iter().enumerate() {
        let Some(id) = normaliser.apply(raw) else {
            dropped += 1;
            continue;
        };
        let value = match &rows.values {
            Some(values) => u64::try_from(values[i]).map_err(|_| {
                Error::Input(format!(
                    "row {} has a negative value; a sum needs none",
                    i + 1
                ))
            })?,
            None => 0,
        };
        let slot = merged.entry(id).or_insert(0);
        *slot = slot.checked_add(value).ok_or_else(over_bound)?;
    }
    if merged.is_empty() {
        return Err(Error::Input(format!(
            "no identifier is left to share: {} rows, {dropped} not of kind {}",
            rows.keys.len(),
            normaliser.spec()
        )));
    }
    if merged.len() > MAX_SET {
        return Err(Error::TooLarge(format!(
            "{} distinct identifiers; at most {MAX_SET} are exchanged",
            merged.len()
        )));
    }
    let size = padded(merged.len(), pad)?;
    let distinct = merged.len() as u64;
    let (ids, values): (Vec<String>, Vec<u64>) = merged.into_iter().unzip();
    let values = if rows.values.is_some() {
        let mut total = 0u64;
        for &v in &values {
            total = total.checked_add(v).ok_or_else(over_bound)?;
        }
        if total > MAX_SUM {
            return Err(over_bound());
        }
        Some(values)
    } else {
        None
    };
    Ok(Prepared {
        ids,
        values,
        stats: Stats {
            rows: rows.keys.len() as u64,
            dropped,
            distinct,
            padded: size as u64,
        },
    })
}

fn over_bound() -> Error {
    Error::Bound(format!(
        "the values total more than {MAX_SUM}, the most a sum can carry; use a smaller unit \
         (a lower --scale) or total fewer rows"
    ))
}

/// This side's identifiers blinded by `k`, with random points to fill the padding, and shuffled.
fn blinded_set(
    ids: &[String],
    size: usize,
    k: &Scalar,
    limits: &Limits,
) -> Result<(Vec<[u8; 32]>, Vec<u32>), Error> {
    let points = blind_with(
        size,
        |i| match ids.get(i) {
            Some(id) => Ok(id_point(id)),
            None => random_point(),
        },
        k,
        limits,
    )?;
    let order = random::permutation(points.len())?;
    Ok((random_apply(&points, &order), order))
}

fn random_apply(points: &[[u8; 32]], order: &[u32]) -> Vec<[u8; 32]> {
    random::apply(points, order)
}

/// What both sides can say about whether their definitions agree.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Agreement {
    pub name: String,
    /// `agree`, `differ`, `theirs_only` or `ours_only`.
    pub status: &'static str,
}

/// Compares two sets of definition digests, by name.
pub fn compare(
    ours: &BTreeMap<String, String>,
    theirs: &BTreeMap<String, String>,
) -> Vec<Agreement> {
    let mut names: Vec<&String> = ours.keys().chain(theirs.keys()).collect();
    names.sort();
    names.dedup();
    names
        .into_iter()
        .map(|name| Agreement {
            name: name.clone(),
            status: match (ours.get(name), theirs.get(name)) {
                (Some(a), Some(b)) if a == b => "agree",
                (Some(_), Some(_)) => "differ",
                (Some(_), None) => "ours_only",
                _ => "theirs_only",
            },
        })
        .collect()
}

fn check_definitions(map: &BTreeMap<String, String>) -> Result<(), Error> {
    if map.len() > 64 {
        return Err(Error::Input("more than 64 definitions".into()));
    }
    map.iter()
        .try_for_each(|(k, v)| check_definition(k, v).map_err(|e| Error::Input(e.to_string())))
}

// ---- start ----

/// What the starter chooses.
#[derive(Debug, Clone)]
pub struct StartRequest {
    pub entity: String,
    pub key: String,
    pub normaliser: Normaliser,
    /// The metric the answerer is asked to total over the overlap.
    pub sum_metric: Option<String>,
    pub definitions: BTreeMap<String, String>,
    pub pad: u64,
    pub min_overlap: u64,
    /// Seconds the offer may be answered for.
    pub valid_for: u64,
}

#[derive(Debug, Clone)]
pub struct Started {
    pub offer: String,
    pub state: Zeroizing<String>,
    pub id: String,
    pub created: u64,
    pub expires: u64,
    pub stats: Stats,
}

/// Makes an offer and the state to keep.
///
/// # Errors
///
/// Any [`Error`] a bad request, bad rows, the deadline or the system's randomness raises.
pub fn start(
    request: &StartRequest,
    rows: &Rows,
    limits: &Limits,
    now: u64,
) -> Result<Started, Error> {
    clean(&request.entity, "--entity")?;
    clean(&request.key, "--key")?;
    if let Some(metric) = &request.sum_metric {
        clean(metric, "--sum")?;
    }
    check_definitions(&request.definitions)?;
    if request.min_overlap == 0 || request.min_overlap > MAX_SET as u64 {
        return Err(Error::Input(format!(
            "--min-overlap must be between 1 and {MAX_SET}"
        )));
    }
    if request.valid_for == 0 || request.valid_for > MAX_VALIDITY {
        return Err(Error::Input(
            "an offer is valid for 1 second to 31 days".into(),
        ));
    }
    if rows.values.is_some() {
        return Err(Error::Input(
            "the starter holds no values: the answerer's are summed".into(),
        ));
    }
    let prepared = prepare(rows, &request.normaliser, request.pad)?;
    let a = random::scalar()?;
    let (points, _) = blinded_set(&prepared.ids, prepared.stats.padded as usize, &a, limits)?;
    let mut id = [0u8; 16];
    random::fill(&mut id)?;
    let offer = Offer {
        id: hex(&id),
        created: now,
        expires: now + request.valid_for,
        entity: request.entity.clone(),
        key: request.key.clone(),
        normaliser: request.normaliser.spec(),
        sum: request.sum_metric.clone(),
        min_overlap: request.min_overlap,
        pad: request.pad,
        definitions: request.definitions.clone(),
        points,
    };
    let text = offer.to_text();
    let state = State {
        role: Role::Starter,
        offer: offer.id.clone(),
        offer_digest: sha256_hex(text.as_bytes()),
        answer_digest: None,
        expires: offer.expires,
        secret: a,
        min_overlap: request.min_overlap,
        sent: offer.points.len() as u64,
        sum_metric: request.sum_metric.clone(),
        scale: 0,
        definitions: request.definitions.clone(),
    };
    Ok(Started {
        offer: text,
        state: state.to_text(),
        id: offer.id,
        created: now,
        expires: offer.expires,
        stats: prepared.stats,
    })
}

// ---- answer ----

/// What the answerer chooses.
#[derive(Debug, Clone)]
pub struct AnswerRequest {
    /// `None` follows the offer's; a normaliser that differs from it is refused.
    pub normaliser: Option<Normaliser>,
    /// With values in the rows: what the metric is called, for the starter to see.
    pub sum_metric: Option<String>,
    /// Decimal places the values were scaled by, for reading the total back.
    pub scale: u32,
    pub definitions: BTreeMap<String, String>,
    pub pad: u64,
    pub min_overlap: u64,
}

#[derive(Debug, Clone)]
pub struct Answered {
    pub answer: String,
    pub state: Zeroizing<String>,
    pub offer: Offer,
    pub stats: Stats,
    pub agreement: Vec<Agreement>,
    pub normaliser: String,
}

/// Reads an offer and answers it.
///
/// # Errors
///
/// [`Error::Expired`] for an offer past its time; [`Error::Refused`] for one too small to be
/// asked about; [`Error::Mismatch`] for settings that disagree with the offer's; and the errors
/// of reading files and rows.
pub fn answer(
    offer_bytes: &[u8],
    request: &AnswerRequest,
    rows: &Rows,
    limits: &Limits,
    now: u64,
) -> Result<Answered, Error> {
    let offer = Offer::parse(offer_bytes)?;
    if offer.created > now + CLOCK_SKEW {
        return Err(Error::Expired(
            "the offer was made in the future; check this machine's clock".into(),
        ));
    }
    if offer.expires <= now {
        return Err(Error::Expired(
            "the offer has expired; ask the other side for a new one".into(),
        ));
    }
    if request.min_overlap == 0 || request.min_overlap > MAX_SET as u64 {
        return Err(Error::Input(format!(
            "--min-overlap must be between 1 and {MAX_SET}"
        )));
    }
    check_definitions(&request.definitions)?;
    if let Some(metric) = &request.sum_metric {
        clean(metric, "--sum")?;
    }
    if (request.sum_metric.is_some()) != rows.values.is_some() {
        return Err(Error::Input(
            "a sum needs a metric name and a value for each row".into(),
        ));
    }
    if request.sum_metric.is_some() && offer.sum.is_none() {
        return Err(Error::Mismatch(
            "the offer asks for no sum, so none is sent; drop --sum to answer it".into(),
        ));
    }
    if (offer.points.len() as u64) < request.min_overlap {
        return Err(Error::Refused(format!(
            "the offer holds {} identifiers, fewer than the minimum overlap of {}: it could not \
             produce a result that is shown",
            offer.points.len(),
            request.min_overlap
        )));
    }
    let normaliser = Normaliser::parse(&offer.normaliser)?;
    if let Some(own) = &request.normaliser
        && own != &normaliser
    {
        return Err(Error::Mismatch(format!(
            "the offer normalises identifiers as {}, but {} was asked for; both sides must match",
            offer.normaliser,
            own.spec()
        )));
    }
    let prepared = prepare(rows, &normaliser, request.pad)?;
    check_distinct(&offer.points, "the offer")?;
    let b = random::scalar()?;
    let blinded = blind_encoded(&offer.points, "the offer", &b, limits)?;
    let order = random::permutation(blinded.len())?;
    let blinded = random_apply(&blinded, &order);

    let size = prepared.stats.padded as usize;
    let (points, order) = blinded_set(&prepared.ids, size, &b, limits)?;
    let (sum, secret, first, second) = match (&request.sum_metric, &prepared.values) {
        (Some(metric), Some(values)) => {
            let (secret, public_bytes) = elgamal::keygen()?;
            let public = group::decode(&public_bytes, "the key", 0)?;
            let mut padded_values = values.clone();
            padded_values.resize(size, 0);
            let (first, second) = elgamal::encrypt_all(&public, &padded_values, limits)?;
            // The values are in the identifiers' order before the shuffle, so the one order that
            // shuffled the points shuffles the ciphertexts with them.
            (
                Some(SumPart {
                    metric: metric.clone(),
                    scale: request.scale,
                    public: public_bytes,
                }),
                secret,
                random_apply(&first, &order),
                random_apply(&second, &order),
            )
        }
        _ => (None, Zeroizing::new(Scalar::ZERO), Vec::new(), Vec::new()),
    };
    let answer = Answer {
        offer: offer.id.clone(),
        offer_digest: sha256_hex(offer_bytes),
        created: now,
        normaliser: normaliser.spec(),
        min_overlap: request.min_overlap,
        pad: request.pad,
        sum,
        definitions: request.definitions.clone(),
        blinded,
        points,
        first,
        second,
    };
    let text = answer.to_text();
    let state = State {
        role: Role::Answerer,
        offer: offer.id.clone(),
        offer_digest: answer.offer_digest.clone(),
        answer_digest: Some(sha256_hex(text.as_bytes())),
        expires: offer.expires,
        secret,
        min_overlap: request.min_overlap,
        sent: answer.points.len() as u64,
        sum_metric: request.sum_metric.clone(),
        scale: request.scale,
        definitions: request.definitions.clone(),
    };
    Ok(Answered {
        agreement: compare(&request.definitions, &offer.definitions),
        normaliser: answer.normaliser,
        stats: prepared.stats,
        state: state.to_text(),
        answer: text,
        offer,
    })
}

// ---- finish ----

/// What the starter learns from an answer.
#[derive(Debug, Clone)]
pub struct Finished {
    /// The size of the overlap, or `None` when it is below the threshold and withheld.
    pub count: Option<u64>,
    pub threshold: u64,
    pub my_size: u64,
    pub their_size: u64,
    /// The metric the answerer sent encrypted values of, if it did.
    pub metric: Option<String>,
    /// The receipt, when one was asked for.
    pub receipt: Option<String>,
    pub agreement: Vec<Agreement>,
}

/// Finishes the starter's side: reads the answer, finds the overlap and, if asked, makes the
/// receipt that tells the answerer the count and carries the encrypted sum.
///
/// # Errors
///
/// [`Error::Mismatch`] for an answer to another offer, [`Error::Expired`] for one that comes too
/// late, and [`Error::InvalidPoint`] and [`Error::Malformed`] for a hostile file.
pub fn finish_answer(
    answer_bytes: &[u8],
    state_bytes: &[u8],
    share: bool,
    limits: &Limits,
    now: u64,
) -> Result<Finished, Error> {
    let state = State::parse(state_bytes)?;
    if state.role != Role::Starter {
        return Err(Error::Mismatch(
            "this state belongs to an answer, not an offer: use it with the receipt".into(),
        ));
    }
    if now > state.expires + CLOCK_SKEW {
        return Err(Error::Expired(
            "the offer's time has passed; start again".into(),
        ));
    }
    let answer = Answer::parse(answer_bytes)?;
    if answer.offer != state.offer || answer.offer_digest != state.offer_digest {
        return Err(Error::Mismatch(
            "this answer is to a different offer than the one this state started".into(),
        ));
    }
    if answer.blinded.len() as u64 != state.sent {
        return Err(Error::Mismatch(
            "the answer returns a different number of points than the offer held".into(),
        ));
    }
    if answer.created > now + CLOCK_SKEW {
        return Err(Error::Expired("the answer was made in the future".into()));
    }
    check_distinct(&answer.blinded, "the answer's blinded offer")?;
    check_distinct(&answer.points, "the answer's identifiers")?;
    validate(&answer.blinded, "the answer's blinded offer", limits)?;

    // The answerer's identifiers, blinded by both secrets, against the starter's, blinded by
    // both: a point in each is an identifier both sides hold.
    let both = blind_encoded(
        &answer.points,
        "the answer's identifiers",
        &state.secret,
        limits,
    )?;
    let mut sorted = answer.blinded.clone();
    sorted.sort_unstable();
    let chosen: Vec<usize> = both
        .iter()
        .enumerate()
        .filter(|(_, p)| sorted.binary_search(p).is_ok())
        .map(|(i, _)| i)
        .collect();
    let count = chosen.len() as u64;
    let threshold = state.min_overlap.max(answer.min_overlap);
    let shown = (count >= threshold).then_some(count);

    let receipt = if share {
        let sum = match (&answer.sum, shown) {
            (Some(part), Some(_)) => {
                validate(&answer.first, "the answer's ciphertexts", limits)?;
                validate(&answer.second, "the answer's ciphertexts", limits)?;
                let public = group::decode(&part.public, "the answer's key", 0)?;
                Some(elgamal::sum_chosen(
                    &public,
                    &answer.first,
                    &answer.second,
                    &chosen,
                    limits,
                )?)
            }
            _ => None,
        };
        Some(
            Receipt {
                offer: state.offer.clone(),
                answer_digest: sha256_hex(answer_bytes),
                created: now,
                withheld: shown.is_none(),
                count: shown,
                sum,
            }
            .to_text(),
        )
    } else {
        None
    };
    Ok(Finished {
        count: shown,
        threshold,
        my_size: state.sent,
        their_size: answer.points.len() as u64,
        metric: answer.sum.as_ref().map(|s| s.metric.clone()),
        receipt,
        agreement: compare(&state.definitions, &answer.definitions),
    })
}

/// What the answerer learns from a receipt.
#[derive(Debug, Clone)]
pub struct Settled {
    pub count: Option<u64>,
    pub threshold: u64,
    /// The total of the answerer's own values over the overlap, in the unit it encrypted them in.
    pub sum: Option<u64>,
    pub scale: u32,
    pub metric: Option<String>,
}

/// Finishes the answerer's side: reads the starter's receipt and decrypts its sum.
///
/// # Errors
///
/// [`Error::Mismatch`] for a receipt that is not for this answer, [`Error::Bound`] for a sum that
/// does not decrypt.
pub fn finish_receipt(
    receipt_bytes: &[u8],
    state_bytes: &[u8],
    limits: &Limits,
    now: u64,
) -> Result<Settled, Error> {
    let state = State::parse(state_bytes)?;
    if state.role != Role::Answerer {
        return Err(Error::Mismatch(
            "this state belongs to an offer, not an answer: use it with the answer".into(),
        ));
    }
    if now > state.expires + MAX_VALIDITY + CLOCK_SKEW {
        return Err(Error::Expired(
            "the receipt comes too long after the offer".into(),
        ));
    }
    let receipt = Receipt::parse(receipt_bytes)?;
    if receipt.offer != state.offer || Some(&receipt.answer_digest) != state.answer_digest.as_ref()
    {
        return Err(Error::Mismatch(
            "this receipt is not for the answer this state made".into(),
        ));
    }
    let sum_asked = state.sum_metric.is_some();
    let Some(count) = receipt.count else {
        return Ok(Settled {
            count: None,
            threshold: state.min_overlap,
            sum: None,
            scale: state.scale,
            metric: state.sum_metric,
        });
    };
    if count < state.min_overlap {
        // The starter should have withheld it; its own minimum is not ours.
        return Ok(Settled {
            count: None,
            threshold: state.min_overlap,
            sum: None,
            scale: state.scale,
            metric: state.sum_metric,
        });
    }
    let sum = match (&receipt.sum, sum_asked) {
        (Some((a, b)), true) => Some(elgamal::decrypt(&state.secret, a, b, limits)?),
        (None, true) => None,
        (Some(_), false) => {
            return Err(Error::Mismatch(
                "the receipt carries a sum, but this answer sent no values".into(),
            ));
        }
        (None, false) => None,
    };
    Ok(Settled {
        count: Some(count),
        threshold: state.min_overlap,
        sum,
        scale: state.scale,
        metric: state.sum_metric,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::handshake::group::Deadline;
    use crate::handshake::wire::{Answer, Offer, Receipt};
    use curve25519_dalek::ristretto::RistrettoPoint;
    use sha2::{Digest, Sha256, Sha512};
    use std::collections::HashMap;

    #[test]
    fn a_label_that_could_reorder_or_hide_what_a_terminal_shows_is_refused() {
        for bad in ["rev\u{202e}enue", "zero\u{200b}width", "line\u{2028}break"] {
            assert!(
                matches!(clean(bad, "--sum"), Err(Error::Input(_))),
                "{bad:?}"
            );
        }
        assert!(clean("revenue \u{e9}", "--sum").is_ok());
    }

    const NOW: u64 = 1_800_000_000;

    fn limits() -> Limits {
        Limits {
            deadline: Deadline::after(600),
            threads: 2,
        }
    }

    fn rows(ids: &[String]) -> Rows {
        Rows {
            keys: ids.to_vec(),
            values: None,
        }
    }

    fn emails(range: std::ops::Range<u32>) -> Vec<String> {
        range.map(|i| format!("Person{i}@Example.com")).collect()
    }

    fn start_request(min: u64, pad: u64) -> StartRequest {
        StartRequest {
            entity: "customer".into(),
            key: "email".into(),
            normaliser: Normaliser::parse("email").unwrap(),
            sum_metric: None,
            definitions: BTreeMap::new(),
            pad,
            min_overlap: min,
            valid_for: 3600,
        }
    }

    fn answer_request(min: u64, pad: u64) -> AnswerRequest {
        AnswerRequest {
            normaliser: None,
            sum_metric: None,
            scale: 0,
            definitions: BTreeMap::new(),
            pad,
            min_overlap: min,
        }
    }

    struct Run {
        offer: String,
        answer: String,
        started: Started,
        answered: Answered,
    }

    fn run(a: &[String], b: &[String], min: u64, pad: u64) -> Run {
        let started = start(&start_request(min, pad), &rows(a), &limits(), NOW).unwrap();
        let answered = answer(
            started.offer.as_bytes(),
            &answer_request(min, pad),
            &rows(b),
            &limits(),
            NOW + 10,
        )
        .unwrap();
        Run {
            offer: started.offer.clone(),
            answer: answered.answer.clone(),
            started,
            answered,
        }
    }

    fn finish(run: &Run, share: bool) -> Finished {
        finish_answer(
            run.answer.as_bytes(),
            run.started.state.as_bytes(),
            share,
            &limits(),
            NOW + 20,
        )
        .unwrap()
    }

    #[test]
    fn the_count_is_the_size_of_the_intersection() {
        for (a, b, expected) in [
            (0..40u32, 25..70u32, 15),
            (0..30, 100..140, 0),
            (0..50, 0..50, 50),
            (0..20, 5..10, 5),
        ] {
            let r = run(&emails(a), &emails(b), 1, 1);
            let f = finish(&r, false);
            assert_eq!(f.count.unwrap_or(0), expected, "overlap {expected}");
            assert!(expected == 0 || f.count == Some(expected));
        }
    }

    #[test]
    fn identifiers_are_matched_after_normalising_not_as_written() {
        let a = vec!["Ada@Example.com".to_string(), " bob@example.com ".into()];
        let b = vec!["ADA@example.COM".to_string(), "carol@example.com".into()];
        let r = run(&a, &b, 1, 1);
        assert_eq!(finish(&r, false).count, Some(1));
    }

    #[test]
    fn rows_sharing_an_identifier_count_once() {
        let a = vec!["a@x.com".to_string(), "A@x.com".into(), "b@x.com".into()];
        let b = vec!["a@x.com".to_string(), "a@x.com".into()];
        let r = run(&a, &b, 1, 1);
        assert_eq!(r.started.stats.distinct, 2);
        assert_eq!(r.started.stats.rows, 3);
        assert_eq!(finish(&r, false).count, Some(1));
    }

    #[test]
    fn rows_that_are_not_identifiers_are_dropped_and_counted() {
        let a = vec!["a@x.com".to_string(), "not an email".into(), "".into()];
        let started = start(&start_request(1, 1), &rows(&a), &limits(), NOW).unwrap();
        assert_eq!(started.stats.dropped, 2);
        assert_eq!(started.stats.distinct, 1);
        let none = vec!["nope".to_string()];
        assert!(matches!(
            start(&start_request(1, 1), &rows(&none), &limits(), NOW),
            Err(Error::Input(_))
        ));
    }

    #[test]
    fn the_sum_is_the_sum_of_the_answerers_values_over_the_overlap() {
        let a = emails(0..60);
        let b = emails(40..100);
        let values: Vec<i64> = (0..b.len() as i64).map(|i| 1000 + i * 37).collect();
        let expected: i64 = b
            .iter()
            .zip(&values)
            .filter(|(id, _)| a.contains(id))
            .map(|(_, v)| v)
            .sum();
        assert!(expected > 0);
        let mut offer_request = start_request(5, 50);
        offer_request.sum_metric = Some("revenue".into());
        let started = start(&offer_request, &rows(&a), &limits(), NOW).unwrap();
        let mut request = answer_request(5, 50);
        request.sum_metric = Some("revenue".into());
        request.scale = 2;
        let answered = answer(
            started.offer.as_bytes(),
            &request,
            &Rows {
                keys: b.clone(),
                values: Some(values),
            },
            &limits(),
            NOW + 1,
        )
        .unwrap();
        let finished = finish_answer(
            answered.answer.as_bytes(),
            started.state.as_bytes(),
            true,
            &limits(),
            NOW + 2,
        )
        .unwrap();
        assert_eq!(finished.count, Some(20));
        assert_eq!(finished.metric.as_deref(), Some("revenue"));
        let settled = finish_receipt(
            finished.receipt.as_ref().unwrap().as_bytes(),
            answered.state.as_bytes(),
            &limits(),
            NOW + 3,
        )
        .unwrap();
        assert_eq!(settled.count, Some(20));
        assert_eq!(settled.sum, Some(expected as u64));
        assert_eq!(settled.scale, 2);
    }

    /// Every encoding of an identifier a file could hold by mistake: the text, its hashes and its
    /// unblinded point.
    fn leaks(files: &[&str], ids: &[String]) -> bool {
        let normaliser = Normaliser::parse("email").unwrap();
        let mut needles: Vec<Vec<u8>> = Vec::new();
        for id in ids {
            let n = normaliser.apply(id).unwrap();
            needles.push(n.as_bytes().to_vec());
            needles.push(Sha256::digest(n.as_bytes()).to_vec());
            needles.push(Sha512::digest(n.as_bytes()).to_vec());
            needles.push(group::id_point(&n).compress().to_bytes().to_vec());
        }
        files.iter().any(|text| {
            let doc: serde_json::Value = serde_json::from_str(text).unwrap();
            let mut blobs = Vec::new();
            for (_, v) in doc.as_object().unwrap() {
                if let Some(s) = v.as_str() {
                    blobs.push(s.as_bytes().to_vec());
                    if let Ok(bytes) = super::super::base64::decode(s, usize::MAX / 2, "x") {
                        for point in bytes.chunks(32) {
                            blobs.push(point.to_vec());
                        }
                    }
                }
            }
            let hexed: Vec<String> = needles.iter().map(|n| hex(n)).collect();
            blobs.iter().any(|b| {
                needles.iter().any(|n| b == n)
                    || hexed
                        .iter()
                        .any(|h| String::from_utf8_lossy(b).contains(h.as_str()))
            }) || needles.iter().filter(|n| n.len() >= 8).any(|n| {
                text.contains(&String::from_utf8_lossy(n).to_string()) && n.iter().all(u8::is_ascii)
            })
        })
    }

    #[test]
    fn no_file_holds_an_identifier_or_a_hash_of_one() {
        let a = emails(0..30);
        let b = emails(10..50);
        let r = run(&a, &b, 1, 1);
        let f = finish(&r, true);
        let all: Vec<String> = emails(0..50);
        let receipt = f.receipt.unwrap();
        assert!(!leaks(&[&r.offer, &r.answer, &receipt], &all));
        // The check can fail: a file that does hold an unblinded point is caught.
        let naive = Offer {
            points: vec![group::id_point("person3@example.com").compress().to_bytes()],
            ..Offer::parse(r.offer.as_bytes()).unwrap()
        };
        assert!(leaks(&[&naive.to_text()], &all));
    }

    #[test]
    fn a_guess_cannot_be_tested_against_a_file() {
        // Knowing the identifier is not enough to make its blinded point: it needs the secret.
        let r = run(&emails(0..30), &emails(0..30), 1, 1);
        let offer = Offer::parse(r.offer.as_bytes()).unwrap();
        let guess = group::id_point("person7@example.com").compress().to_bytes();
        assert!(!offer.points.contains(&guess));
        let answer = Answer::parse(r.answer.as_bytes()).unwrap();
        assert!(!answer.points.contains(&guess));
        assert!(!answer.blinded.contains(&guess));
        // And the two sides' blindings of one identifier differ.
        assert!(offer.points.iter().all(|p| !answer.points.contains(p)));
    }

    #[test]
    fn the_order_of_a_list_says_nothing_of_the_order_of_the_rows() {
        let ids: Vec<String> = (0..200).map(|i| format!("id{i}")).collect();
        let k = random::scalar().unwrap();
        let (points, order) = blinded_set(&ids, ids.len(), &k, &limits()).unwrap();
        assert_ne!(order, (0..200).collect::<Vec<u32>>());
        for (place, &source) in order.iter().enumerate() {
            let expected = (*k * group::id_point(&ids[source as usize]))
                .compress()
                .to_bytes();
            assert_eq!(points[place], expected);
        }
    }

    #[test]
    fn lists_are_padded_to_the_bucket_and_padding_changes_no_result() {
        let a = emails(0..37);
        let b = emails(20..90);
        let r = run(&a, &b, 1, 64);
        let offer = Offer::parse(r.offer.as_bytes()).unwrap();
        let answer = Answer::parse(r.answer.as_bytes()).unwrap();
        assert_eq!(offer.points.len(), 64);
        assert_eq!(answer.points.len(), 128);
        assert_eq!(answer.blinded.len(), 64);
        assert_eq!(finish(&r, false).count, Some(17));
        let sizes = finish(&r, false);
        assert_eq!((sizes.my_size, sizes.their_size), (64, 128));
        assert_eq!(r.answered.stats.distinct, 70);
        assert_eq!(r.answered.stats.padded, 128);
    }

    #[test]
    fn two_sets_in_the_same_bucket_give_files_of_the_same_size() {
        let small = run(&emails(0..10), &emails(0..10), 1, 100);
        let large = run(&emails(0..90), &emails(0..90), 1, 100);
        assert_eq!(small.offer.len(), large.offer.len());
        assert_eq!(small.answer.len(), large.answer.len());
    }

    #[test]
    fn a_result_below_the_minimum_overlap_is_withheld_and_so_is_its_receipt() {
        let r = run(&emails(0..50), &emails(45..95), 10, 1);
        let f = finish(&r, true);
        assert_eq!(f.count, None, "5 shared, minimum 10");
        let receipt = Receipt::parse(f.receipt.unwrap().as_bytes()).unwrap();
        assert!(receipt.withheld && receipt.count.is_none() && receipt.sum.is_none());
        let settled = finish_receipt(
            &Receipt::to_text(&receipt).into_bytes(),
            r.answered.state.as_bytes(),
            &limits(),
            NOW + 30,
        )
        .unwrap();
        assert_eq!(settled.count, None);
    }

    #[test]
    fn the_stricter_minimum_of_the_two_sides_applies() {
        let started = start(&start_request(2, 1), &rows(&emails(0..50)), &limits(), NOW).unwrap();
        let answered = answer(
            started.offer.as_bytes(),
            &answer_request(31, 1),
            &rows(&emails(20..60)),
            &limits(),
            NOW,
        )
        .unwrap();
        let f = finish_answer(
            answered.answer.as_bytes(),
            started.state.as_bytes(),
            false,
            &limits(),
            NOW,
        )
        .unwrap();
        assert_eq!(f.threshold, 31);
        assert_eq!(
            f.count, None,
            "30 are shared: the starter's minimum of 2 is met, the answerer's 31 is not"
        );
    }

    #[test]
    fn an_offer_smaller_than_the_minimum_is_refused_before_any_work() {
        let started = start(&start_request(1, 1), &rows(&emails(0..5)), &limits(), NOW).unwrap();
        let refused = answer(
            started.offer.as_bytes(),
            &answer_request(10, 1),
            &rows(&emails(0..50)),
            &limits(),
            NOW,
        );
        assert!(matches!(refused, Err(Error::Refused(_))));
    }

    #[test]
    fn an_expired_offer_and_one_from_the_future_are_refused() {
        let started = start(&start_request(1, 1), &rows(&emails(0..20)), &limits(), NOW).unwrap();
        let bytes = started.offer.as_bytes();
        let ask = |now| {
            answer(
                bytes,
                &answer_request(1, 1),
                &rows(&emails(0..20)),
                &limits(),
                now,
            )
        };
        assert!(ask(NOW + 3599).is_ok());
        assert!(matches!(ask(NOW + 3600), Err(Error::Expired(_))));
        assert!(matches!(ask(NOW + 10 * 86_400), Err(Error::Expired(_))));
        assert!(matches!(ask(NOW - 2 * 86_400), Err(Error::Expired(_))));
    }

    #[test]
    fn an_answer_to_another_offer_is_refused_by_the_state_it_is_not_for() {
        let one = run(&emails(0..30), &emails(0..30), 1, 1);
        let two = run(&emails(0..30), &emails(0..30), 1, 1);
        let crossed = finish_answer(
            two.answer.as_bytes(),
            one.started.state.as_bytes(),
            false,
            &limits(),
            NOW + 20,
        );
        assert!(matches!(crossed, Err(Error::Mismatch(_))));
    }

    #[test]
    fn an_answer_cannot_be_replayed_after_the_offer_has_long_expired() {
        let r = run(&emails(0..30), &emails(0..30), 1, 1);
        let late = finish_answer(
            r.answer.as_bytes(),
            r.started.state.as_bytes(),
            false,
            &limits(),
            NOW + 3600 + 2 * 86_400,
        );
        assert!(matches!(late, Err(Error::Expired(_))));
    }

    #[test]
    fn a_receipt_for_another_answer_is_refused() {
        let one = run(&emails(0..30), &emails(0..30), 1, 1);
        let two = run(&emails(0..30), &emails(0..30), 1, 1);
        let receipt = finish(&two, true).receipt.unwrap();
        let crossed = finish_receipt(
            receipt.as_bytes(),
            one.answered.state.as_bytes(),
            &limits(),
            NOW + 40,
        );
        assert!(matches!(crossed, Err(Error::Mismatch(_))));
    }

    #[test]
    fn the_wrong_kind_of_state_is_refused() {
        let r = run(&emails(0..30), &emails(0..30), 1, 1);
        let receipt = finish(&r, true).receipt.unwrap();
        assert!(matches!(
            finish_answer(
                r.answer.as_bytes(),
                r.answered.state.as_bytes(),
                false,
                &limits(),
                NOW
            ),
            Err(Error::Mismatch(_))
        ));
        assert!(matches!(
            finish_receipt(
                receipt.as_bytes(),
                r.started.state.as_bytes(),
                &limits(),
                NOW
            ),
            Err(Error::Mismatch(_))
        ));
    }

    fn reencode(
        text: &str,
        edit: impl FnOnce(&mut serde_json::Map<String, serde_json::Value>),
    ) -> String {
        let mut value: serde_json::Value = serde_json::from_str(text).unwrap();
        edit(value.as_object_mut().unwrap());
        serde_json::to_string(&value).unwrap()
    }

    fn with_points(text: &str, key: &str, edit: impl FnOnce(&mut Vec<[u8; 32]>)) -> String {
        reencode(text, |m| {
            let blob = m[key].as_str().unwrap();
            let bytes = super::super::base64::decode(blob, usize::MAX / 2, key).unwrap();
            let mut points: Vec<[u8; 32]> =
                bytes.chunks(32).map(|c| c.try_into().unwrap()).collect();
            edit(&mut points);
            m.insert(
                key.into(),
                super::super::base64::encode(points.as_flattened()).into(),
            );
        })
    }

    #[test]
    fn a_hostile_offer_is_refused_by_the_answerer() {
        let started = start(&start_request(1, 1), &rows(&emails(0..20)), &limits(), NOW).unwrap();
        for (name, text) in [
            (
                "identity",
                with_points(&started.offer, "points", |p| p[3] = [0; 32]),
            ),
            (
                "invalid",
                with_points(&started.offer, "points", |p| p[3] = [0xff; 32]),
            ),
            (
                "repeated",
                with_points(&started.offer, "points", |p| p[4] = p[3]),
            ),
            ("cut", with_points(&started.offer, "points", |p| p.clear())),
        ] {
            let result = answer(
                text.as_bytes(),
                &answer_request(1, 1),
                &rows(&emails(0..20)),
                &limits(),
                NOW,
            );
            assert!(
                matches!(result, Err(Error::InvalidPoint(_) | Error::Malformed(_))),
                "{name}: {result:?}"
            );
        }
    }

    #[test]
    fn a_hostile_answer_is_refused_by_the_starter() {
        let r = run(&emails(0..20), &emails(0..20), 1, 1);
        for (name, key, text) in [
            (
                "identity in the blinded offer",
                "blinded",
                with_points(&r.answer, "blinded", |p| p[2] = [0; 32]),
            ),
            (
                "invalid in the blinded offer",
                "blinded",
                with_points(&r.answer, "blinded", |p| p[2] = [0xff; 32]),
            ),
            (
                "repeat in the blinded offer",
                "blinded",
                with_points(&r.answer, "blinded", |p| p[2] = p[1]),
            ),
            (
                "invalid in the identifiers",
                "points",
                with_points(&r.answer, "points", |p| p[2] = [0xee; 32]),
            ),
            (
                "repeat in the identifiers",
                "points",
                with_points(&r.answer, "points", |p| p[2] = p[1]),
            ),
            (
                "a point too few",
                "blinded",
                with_points(&r.answer, "blinded", |p| {
                    p.pop();
                }),
            ),
            (
                "a point too many",
                "blinded",
                with_points(&r.answer, "blinded", |p| p.push([9; 32])),
            ),
        ] {
            let result = finish_answer(
                text.as_bytes(),
                r.started.state.as_bytes(),
                false,
                &limits(),
                NOW + 5,
            );
            assert!(result.is_err(), "{name} ({key}) was accepted");
        }
        assert!(finish_answer(b"{}", r.started.state.as_bytes(), false, &limits(), NOW).is_err());
        assert!(
            finish_answer(
                &[0xff, 0xfe],
                r.started.state.as_bytes(),
                false,
                &limits(),
                NOW
            )
            .is_err()
        );
    }

    #[test]
    fn a_state_that_is_garbage_is_refused() {
        let r = run(&emails(0..20), &emails(0..20), 1, 1);
        assert!(matches!(
            finish_answer(r.answer.as_bytes(), b"nonsense", false, &limits(), NOW),
            Err(Error::State(_))
        ));
    }

    #[test]
    fn normalisers_that_disagree_are_refused_and_the_offers_is_followed_by_default() {
        let started = start(&start_request(1, 1), &rows(&emails(0..20)), &limits(), NOW).unwrap();
        let mut request = answer_request(1, 1);
        request.normaliser = Some(Normaliser::parse("email+plus").unwrap());
        assert!(matches!(
            answer(
                started.offer.as_bytes(),
                &request,
                &rows(&emails(0..20)),
                &limits(),
                NOW
            ),
            Err(Error::Mismatch(_))
        ));
        request.normaliser = Some(Normaliser::parse("email").unwrap());
        assert!(
            answer(
                started.offer.as_bytes(),
                &request,
                &rows(&emails(0..20)),
                &limits(),
                NOW
            )
            .is_ok()
        );
    }

    #[test]
    fn a_sum_nobody_asked_for_is_refused_and_so_are_values_without_a_name() {
        let started = start(&start_request(1, 1), &rows(&emails(0..20)), &limits(), NOW).unwrap();
        let mut request = answer_request(1, 1);
        request.sum_metric = Some("revenue".into());
        let with_values = Rows {
            keys: emails(0..20),
            values: Some(vec![1; 20]),
        };
        assert!(matches!(
            answer(
                started.offer.as_bytes(),
                &request,
                &with_values,
                &limits(),
                NOW
            ),
            Err(Error::Mismatch(_))
        ));
        assert!(matches!(
            answer(
                started.offer.as_bytes(),
                &answer_request(1, 1),
                &with_values,
                &limits(),
                NOW
            ),
            Err(Error::Input(_))
        ));
    }

    #[test]
    fn values_that_are_negative_or_too_large_to_decrypt_are_refused() {
        let ids = emails(0..3);
        let n = Normaliser::parse("email").unwrap();
        let negative = Rows {
            keys: ids.clone(),
            values: Some(vec![1, -1, 1]),
        };
        assert!(matches!(prepare(&negative, &n, 1), Err(Error::Input(_))));
        let huge = Rows {
            keys: ids.clone(),
            values: Some(vec![MAX_SUM as i64, 1, 0]),
        };
        assert!(matches!(prepare(&huge, &n, 1), Err(Error::Bound(_))));
        let overflow = Rows {
            keys: vec!["a@x.com".into(), "a@x.com".into()],
            values: Some(vec![i64::MAX, i64::MAX]),
        };
        assert!(matches!(prepare(&overflow, &n, 1), Err(Error::Bound(_))));
        let edge = Rows {
            keys: ids,
            values: Some(vec![MAX_SUM as i64, 0, 0]),
        };
        assert!(prepare(&edge, &n, 1).is_ok());
        let ragged = Rows {
            keys: emails(0..3),
            values: Some(vec![1]),
        };
        assert!(prepare(&ragged, &n, 1).is_err());
    }

    #[test]
    fn a_sum_that_was_altered_does_not_decrypt() {
        let mut offer_request = start_request(1, 1);
        offer_request.sum_metric = Some("revenue".into());
        let started = start(&offer_request, &rows(&emails(0..20)), &limits(), NOW).unwrap();
        let mut request = answer_request(1, 1);
        request.sum_metric = Some("revenue".into());
        let answered = answer(
            started.offer.as_bytes(),
            &request,
            &Rows {
                keys: emails(0..20),
                values: Some(vec![5; 20]),
            },
            &limits(),
            NOW,
        )
        .unwrap();
        let f = finish_answer(
            answered.answer.as_bytes(),
            started.state.as_bytes(),
            true,
            &limits(),
            NOW,
        )
        .unwrap();
        let mut receipt = Receipt::parse(f.receipt.unwrap().as_bytes()).unwrap();
        // Swap the halves, as a tampering would: it is no longer a sum of anything.
        let (a, b) = receipt.sum.unwrap();
        receipt.sum = Some((b, a));
        let result = finish_receipt(
            receipt.to_text().as_bytes(),
            answered.state.as_bytes(),
            &limits(),
            NOW,
        );
        assert!(
            matches!(result, Err(Error::Bound(_) | Error::InvalidPoint(_))),
            "{result:?}"
        );
    }

    #[test]
    fn definitions_are_compared_by_name() {
        let ours = BTreeMap::from([
            ("a".to_string(), "00".repeat(32)),
            ("b".to_string(), "11".repeat(32)),
            ("c".to_string(), "22".repeat(32)),
        ]);
        let theirs = BTreeMap::from([
            ("a".to_string(), "00".repeat(32)),
            ("b".to_string(), "99".repeat(32)),
            ("d".to_string(), "22".repeat(32)),
        ]);
        let status: Vec<(String, &str)> = compare(&ours, &theirs)
            .into_iter()
            .map(|a| (a.name, a.status))
            .collect();
        assert_eq!(
            status,
            vec![
                ("a".into(), "agree"),
                ("b".into(), "differ"),
                ("c".into(), "ours_only"),
                ("d".into(), "theirs_only")
            ]
        );
        let mut request = start_request(1, 1);
        request.definitions = ours;
        let started = start(&request, &rows(&emails(0..20)), &limits(), NOW).unwrap();
        let mut reply = answer_request(1, 1);
        reply.definitions = theirs;
        let answered = answer(
            started.offer.as_bytes(),
            &reply,
            &rows(&emails(0..20)),
            &limits(),
            NOW,
        )
        .unwrap();
        assert_eq!(answered.agreement.len(), 4);
        let f = finish_answer(
            answered.answer.as_bytes(),
            started.state.as_bytes(),
            false,
            &limits(),
            NOW,
        )
        .unwrap();
        assert_eq!(
            f.agreement.iter().filter(|a| a.status == "differ").count(),
            1
        );
    }

    #[test]
    fn a_request_that_is_not_usable_is_refused() {
        let ids = rows(&emails(0..20));
        let mut request = start_request(1, 1);
        request.entity = "bad\u{1b}".into();
        assert!(start(&request, &ids, &limits(), NOW).is_err());
        let mut request = start_request(0, 1);
        assert!(start(&request, &ids, &limits(), NOW).is_err());
        request = start_request(1, 0);
        assert!(start(&request, &ids, &limits(), NOW).is_err());
        request = start_request(1, 1);
        request.valid_for = 0;
        assert!(start(&request, &ids, &limits(), NOW).is_err());
        request.valid_for = MAX_VALIDITY + 1;
        assert!(start(&request, &ids, &limits(), NOW).is_err());
        request = start_request(1, 1);
        request.definitions.insert("Bad Name".into(), "x".into());
        assert!(start(&request, &ids, &limits(), NOW).is_err());
    }

    #[test]
    fn padding_that_would_pass_the_cap_is_refused() {
        assert_eq!(padded(5, 1000).unwrap(), 1000);
        assert_eq!(padded(1000, 1000).unwrap(), 1000);
        assert_eq!(padded(1001, 1000).unwrap(), 2000);
        assert_eq!(padded(MAX_SET, 1).unwrap(), MAX_SET);
        assert!(matches!(padded(MAX_SET - 1, 5), Err(Error::TooLarge(_))));
        assert!(padded(5, 0).is_err());
        assert!(padded(5, MAX_SET as u64 + 1).is_err());
    }

    #[test]
    fn an_offer_names_no_value_of_its_own() {
        let mut values = rows(&emails(0..20));
        values.values = Some(vec![1; 20]);
        assert!(start(&start_request(1, 1), &values, &limits(), NOW).is_err());
    }

    #[test]
    fn a_point_is_blinded_so_that_equal_identifiers_meet_only_under_both_secrets() {
        let (a, b) = (random::scalar().unwrap(), random::scalar().unwrap());
        let p: RistrettoPoint = group::id_point("x");
        assert_eq!(*a * (*b * p), *b * (*a * p));
        assert_ne!(*a * p, *b * p);
    }

    /// The starter knows its own secret and which offer position holds which identifier, so if the
    /// answerer returned the offer's points in the offer's order, the matches would name the shared
    /// identifiers. The answerer's shuffle is what stops it.
    #[test]
    fn the_starter_cannot_link_matches_to_its_own_identifiers() {
        let normaliser = Normaliser::parse("email").unwrap();
        let ours = emails(0..200);
        let started = start(&start_request(1, 1), &rows(&ours), &limits(), NOW).unwrap();
        let answered = answer(
            started.offer.as_bytes(),
            &answer_request(1, 1),
            &rows(&emails(100..300)),
            &limits(),
            NOW,
        )
        .unwrap();
        let state = State::parse(started.state.as_bytes()).unwrap();
        let offer = Offer::parse(started.offer.as_bytes()).unwrap();
        let reply = Answer::parse(answered.answer.as_bytes()).unwrap();
        let position: HashMap<[u8; 32], usize> = offer
            .points
            .iter()
            .enumerate()
            .map(|(j, p)| (*p, j))
            .collect();
        let mut id_at = vec![String::new(); offer.points.len()];
        for id in &ours {
            let n = normaliser.apply(id).unwrap();
            let p = (*state.secret * group::id_point(&n)).compress().to_bytes();
            id_at[position[&p]] = n;
        }
        let both: std::collections::HashSet<[u8; 32]> = reply
            .points
            .iter()
            .map(|p| {
                (*state.secret * group::decode(p, "x", 0).unwrap())
                    .compress()
                    .to_bytes()
            })
            .collect();
        let shared: std::collections::HashSet<String> = (100..200)
            .map(|i| format!("person{i}@example.com"))
            .collect();
        let named = reply
            .blinded
            .iter()
            .enumerate()
            .filter(|(_, p)| both.contains(*p))
            .filter(|(j, _)| shared.contains(&id_at[*j]))
            .count();
        // Linked at random, a hundred matches name about half of the offer's positions' owners.
        assert!(
            named < 80,
            "{named} of 100 shared identifiers are named by their position"
        );
    }
}

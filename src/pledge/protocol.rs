//! The three steps of a pledge check (offer, answer, finish) and the check of a receipt, over the
//! files of [`super::wire`] and the group, ciphertexts and randomness of `crate::handshake`.
//!
//! The starter offers every key of its schedule, blinded by its secret `a` and shuffled. The
//! answerer blinds the offer again by its secret `b`, and sends its own assets as groups of points,
//! one per kind of key the offer holds too, blinded by `b`, padded and shuffled by asset, each with
//! its amount advanced encrypted under a key only it holds. The starter blinds those by `a`: a point
//! it also finds among the offer's, blinded by both, is a key both schedules hold, and an asset of
//! the answerer with any such point is shared. So the count is of assets, however many keys each
//! carries, and the starter adds the shared assets' ciphertexts for the answerer to read.
//!
//! With both sides' consent the answerer returns the offer's points in the offer's order, so the
//! starter can tell which of its own keys, and so which of its own rows, the answerer holds.
//!
//! Each step takes what it reads as bytes and gives the text of the files to write, and time is a
//! parameter, so the steps are tested without a disk or a clock.

use std::collections::{BTreeMap, BTreeSet};

use curve25519_dalek::scalar::Scalar;
use sha2::{Digest, Sha256};
use zeroize::Zeroizing;

use super::normalise::KeyKind;
use super::schedule::{self, Checked, Schedule};
use super::state::{PADDING, Role, Rows, State};
use super::wire::{Answer, Offer, Receipt, Signature, SumPart, signing_domain};
use crate::handshake::elgamal::{self, MAX_SUM};
use crate::handshake::group::{
    self, Limits, blind_encoded, blind_with, check_distinct, id_point, random_point, validate,
};
use crate::handshake::{CLOCK_SKEW, Error, MAX_SET, MAX_VALIDITY, hex, random, sha256_hex, unhex};

/// Separates a commitment to a schedule from every other hash.
const COMMITMENT_DOMAIN: &[u8] = b"konstruct-pledge-v1/schedule\0";

fn clean(text: Option<&String>, what: &str) -> Result<(), Error> {
    if let Some(text) = text
        && (text.is_empty() || text.len() > 128 || !crate::handshake::wire::shown_as_written(text))
    {
        return Err(Error::Input(format!(
            "{what} must be 1 to 128 characters with no control or invisible formatting characters"
        )));
    }
    Ok(())
}

fn check_min_overlap(min: u64) -> Result<(), Error> {
    if min == 0 || min > MAX_SET as u64 {
        return Err(Error::Input(format!(
            "--min-overlap must be between 1 and {MAX_SET}"
        )));
    }
    Ok(())
}

fn padded(n: usize, pad: u64, what: &str) -> Result<usize, Error> {
    if pad == 0 || pad > MAX_SET as u64 {
        return Err(Error::Input(format!(
            "--pad must be between 1 and {MAX_SET}"
        )));
    }
    let pad = pad as usize;
    let size = n.div_ceil(pad) * pad;
    if size > MAX_SET {
        return Err(Error::TooLarge(format!(
            "{n} {what} padded to buckets of {pad} make {size}; at most {MAX_SET} are exchanged"
        )));
    }
    Ok(size)
}

// ---- commitments ----

/// What a side commits to: the SHA-256 of the schedule's bytes, as they were read, and how it read
/// them (`binding`: the keys and their columns, the kind of asset or its column, the column of the
/// amounts and their scale, as the surface writes them), so that the same file read another way
/// is another commitment.
#[derive(Debug, Clone, Copy)]
pub struct Source<'a> {
    pub digest: &'a [u8; 32],
    pub binding: &'a str,
}

/// The commitment of `role` in the check of `offer` to `source`, under the opening `nonce`.
pub fn commit_with(role: &str, offer: &str, nonce: &[u8; 32], source: Source<'_>) -> String {
    let mut hash = Sha256::new();
    hash.update(COMMITMENT_DOMAIN);
    hash.update(role.as_bytes());
    hash.update([0]);
    hash.update(offer.as_bytes());
    hash.update([0]);
    hash.update(nonce);
    hash.update(source.digest);
    hash.update(Sha256::digest(source.binding.as_bytes()));
    hex(&hash.finalize())
}

/// A fresh commitment to a schedule, and its opening, which the side keeps to show later which
/// schedule it used and how it read it. A file's digest alone could be tested against a guessed
/// schedule; with the opening's 32 random bytes it cannot.
fn commit(role: &str, offer: &str, source: Source<'_>) -> Result<(String, String), Error> {
    let mut nonce = Zeroizing::new([0u8; 32]);
    random::fill(&mut *nonce)?;
    Ok((commit_with(role, offer, &nonce, source), hex(&*nonce)))
}

/// Whether `opening` opens `commitment`, made by `role` in the check of `offer`, to `source`.
///
/// # Errors
///
/// [`Error::Input`] for a commitment or opening that is not 64 hexadecimal digits.
pub fn opens(
    commitment: &str,
    opening: &str,
    role: &str,
    offer: &str,
    source: Source<'_>,
) -> Result<bool, Error> {
    let nonce: [u8; 32] = unhex(opening, 32, "the opening")
        .map_err(|e| Error::Input(e.to_string()))?
        .try_into()
        .map_err(|_| Error::Input("the opening is 32 bytes".into()))?;
    unhex(commitment, 32, "the commitment").map_err(|e| Error::Input(e.to_string()))?;
    Ok(commit_with(role, offer, &nonce, source) == commitment)
}

/// The public key of a signing key's seed.
fn public_key(seed: &[u8]) -> Result<[u8; 32], Error> {
    crate::proof::sign::public_key(seed).map_err(|e| Error::Input(format!("the signing key: {e}")))
}

// ---- offer ----

/// What the starter chooses.
#[derive(Debug, Clone)]
pub struct OfferRequest {
    pub borrower: Option<String>,
    pub facility: Option<String>,
    /// Ask the answerer for its amounts advanced, encrypted for it.
    pub sum: bool,
    /// Ask to learn which of this side's own assets are shared.
    pub reveal: bool,
    /// Decimal places the schedule's amounts were scaled by, for showing what this side
    /// advanced against its shared assets.
    pub scale: u32,
    pub pad: u64,
    pub min_overlap: u64,
    pub valid_for: u64,
    /// The public key the starter will sign the receipt with, named in the offer so the answerer
    /// countersigns no receipt another key made.
    pub starter_key: [u8; 32],
}

#[derive(Debug, Clone)]
pub struct Offered {
    pub offer: String,
    pub state: Zeroizing<String>,
    pub id: String,
    pub expires: u64,
    pub checked: Checked,
    /// How many keys were offered, before padding.
    pub keys: u64,
    pub points: u64,
    pub commitment: String,
    pub opening: String,
}

/// Makes an offer of a schedule's keys and the state to keep.
///
/// # Errors
///
/// Any [`Error`] a bad request, a bad schedule, the deadline or the system's randomness raises.
pub fn offer(
    request: &OfferRequest,
    schedule: &Schedule,
    source: Source<'_>,
    limits: &Limits,
    now: u64,
) -> Result<Offered, Error> {
    clean(request.borrower.as_ref(), "--borrower")?;
    clean(request.facility.as_ref(), "--facility")?;
    check_min_overlap(request.min_overlap)?;
    if request.valid_for == 0 || request.valid_for > MAX_VALIDITY {
        return Err(Error::Input(
            "an offer is valid for 1 second to 31 days".into(),
        ));
    }
    let checked = schedule::check(schedule)?;
    let mut keys: Vec<&str> = Vec::new();
    let mut origin: Vec<u32> = Vec::new();
    for (index, asset) in checked.assets.iter().enumerate() {
        for (position, key) in asset.keys.iter().enumerate() {
            if let Some(key) = key {
                keys.push(key);
                origin.push(((index as u32) << 4) | position as u32);
            }
        }
    }
    if keys.is_empty() {
        return Err(Error::Input(format!(
            "no row has a key to offer: {} rows, {} refused",
            checked.rows, checked.refused_total
        )));
    }
    let size = padded(keys.len(), request.pad, "keys")?;
    let a = random::scalar()?;
    let points = blind_with(
        size,
        |i| keys.get(i).map_or_else(random_point, |k| Ok(id_point(k))),
        &a,
        limits,
    )?;
    let order = random::permutation(size)?;
    let points = random::apply(&points, &order);
    let rows = request.reveal.then(|| Rows {
        positions: order
            .iter()
            .map(|&i| origin.get(i as usize).copied().unwrap_or(PADDING))
            .collect(),
        rows: checked.assets.iter().map(|a| a.row).collect(),
        amounts: checked
            .advanced
            .map(|_| checked.assets.iter().map(|a| a.amount).collect()),
    });
    let mut id = [0u8; 16];
    random::fill(&mut id)?;
    let id = hex(&id);
    let (commitment, opening) = commit("starter", &id, source)?;
    let offer = Offer {
        id,
        created: now,
        expires: now + request.valid_for,
        borrower: request.borrower.clone(),
        facility: request.facility.clone(),
        kinds: schedule.specs.clone(),
        sum: request.sum,
        reveal: request.reveal,
        min_overlap: request.min_overlap,
        pad: request.pad,
        commitment: commitment.clone(),
        starter_key: request.starter_key,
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
        sent: size as u64,
        assets: checked.assets.len() as u64,
        starter_key: request.starter_key,
        kinds: schedule.specs.clone(),
        reveal: request.reveal,
        sum: request.sum,
        scale: request.scale,
        borrower: request.borrower.clone(),
        starter_facility: request.facility.clone(),
        answerer_facility: None,
        starter_commitment: commitment.clone(),
        answerer_commitment: None,
        rows,
    };
    Ok(Offered {
        offer: text,
        state: state.to_text(),
        id: offer.id,
        expires: offer.expires,
        keys: keys.len() as u64,
        points: size as u64,
        checked,
        commitment,
        opening,
    })
}

// ---- answer ----

/// What the answerer chooses.
#[derive(Debug, Clone)]
pub struct AnswerRequest {
    pub facility: Option<String>,
    /// Consent to the starter learning which of its own assets are shared.
    pub reveal: bool,
    /// Send the amounts advanced, kept to this many decimal places, if the offer asks for them and
    /// the schedule has them. `None` sends none.
    pub scale: Option<u32>,
    pub pad: u64,
    pub min_overlap: u64,
}

#[derive(Debug, Clone)]
pub struct Answered {
    pub answer: String,
    pub state: Zeroizing<String>,
    pub offer: Offer,
    pub checked: Checked,
    /// The kinds of key compared on: this side's, of the kinds the offer holds too.
    pub kinds: Vec<KeyKind>,
    /// Assets sent, before padding.
    pub assets: u64,
    pub padded: u64,
    pub sum: bool,
    pub reveal: bool,
    pub commitment: String,
    pub opening: String,
}

/// Reads an offer and answers it with a schedule.
///
/// # Errors
///
/// [`Error::Expired`] for an offer past its time; [`Error::Refused`] for one too small to be
/// asked about; [`Error::Mismatch`] for a consent the offer did not ask for or no kind of key in
/// common; and the errors of reading files and rows.
pub fn answer(
    offer_bytes: &[u8],
    request: &AnswerRequest,
    schedule: &Schedule,
    source: Source<'_>,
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
            "the offer has expired; ask the other lender for a new one".into(),
        ));
    }
    clean(request.facility.as_ref(), "--facility")?;
    check_min_overlap(request.min_overlap)?;
    if request.reveal && !offer.reveal {
        return Err(Error::Mismatch(
            "the offer does not ask to reveal matches, so there is nothing to consent to; drop \
             --reveal-matches"
                .into(),
        ));
    }
    if (offer.points.len() as u64) < request.min_overlap {
        return Err(Error::Refused(format!(
            "the offer holds {} keys, fewer than the minimum overlap of {}: it could not produce a \
             result that is shown",
            offer.points.len(),
            request.min_overlap
        )));
    }
    let checked = schedule::check(schedule)?;
    let common: Vec<usize> = (0..schedule.specs.len())
        .filter(|&p| offer.kinds.contains(&schedule.specs[p]))
        .collect();
    if common.is_empty() {
        let names = |kinds: &[KeyKind]| {
            kinds
                .iter()
                .map(|k| k.name())
                .collect::<Vec<_>>()
                .join(", ")
        };
        return Err(Error::Mismatch(format!(
            "the offer's keys are {}, and yours are {}: there is no kind of key to compare on",
            names(&offer.kinds),
            names(&schedule.specs)
        )));
    }
    let kinds: Vec<KeyKind> = common.iter().map(|&p| schedule.specs[p]).collect();
    let width = kinds.len();
    // Each asset as its keys of the kinds compared on, and its amount.
    let assets: Vec<(Vec<Option<&str>>, u64)> = checked
        .assets
        .iter()
        .map(|a| {
            (
                common
                    .iter()
                    .map(|&p| a.keys[p].as_deref())
                    .collect::<Vec<_>>(),
                a.amount,
            )
        })
        .filter(|(keys, _)| keys.iter().any(Option::is_some))
        .collect();
    if assets.is_empty() {
        return Err(Error::Input(
            "none of your assets has a key of a kind the offer holds".into(),
        ));
    }
    let size = padded(assets.len(), request.pad, "assets")?;
    if size * width > MAX_SET {
        return Err(Error::TooLarge(format!(
            "{size} assets of {width} keys each make more than {MAX_SET} points"
        )));
    }
    let send_sum = offer.sum && checked.advanced.is_some() && request.scale.is_some();
    if send_sum {
        let total = assets
            .iter()
            .try_fold(0u64, |t, (_, v)| t.checked_add(*v))
            .unwrap_or(u64::MAX);
        if total > MAX_SUM {
            return Err(Error::Bound(format!(
                "the amounts advanced total more than {MAX_SUM}, the most a sum can carry; use a \
                 smaller unit (a lower --scale) or answer without amounts (--no-sum)"
            )));
        }
    }
    let reveal = request.reveal;

    check_distinct(&offer.points, "the offer")?;
    let b = random::scalar()?;
    let mut blinded = blind_encoded(&offer.points, "the offer", &b, limits)?;
    if !reveal {
        let order = random::permutation(blinded.len())?;
        blinded = random::apply(&blinded, &order);
    }
    let flat = blind_with(
        size * width,
        |i| match assets.get(i / width).and_then(|(keys, _)| keys[i % width]) {
            Some(key) => Ok(id_point(key)),
            None => random_point(),
        },
        &b,
        limits,
    )?;
    let order = random::permutation(size)?;
    let mut points = Vec::with_capacity(flat.len());
    for &j in &order {
        let start = j as usize * width;
        points.extend_from_slice(&flat[start..start + width]);
    }
    let (sum, secret, first, second) = if send_sum {
        let (secret, public_bytes) = elgamal::keygen()?;
        let public = group::decode(&public_bytes, "the key", 0)?;
        let mut values: Vec<u64> = assets.iter().map(|(_, v)| *v).collect();
        values.resize(size, 0);
        let (first, second) = elgamal::encrypt_all(&public, &values, limits)?;
        (
            Some(SumPart {
                scale: request.scale.unwrap_or(0),
                public: public_bytes,
            }),
            secret,
            random::apply(&first, &order),
            random::apply(&second, &order),
        )
    } else {
        (None, Zeroizing::new(Scalar::ZERO), Vec::new(), Vec::new())
    };
    let (commitment, opening) = commit("answerer", &offer.id, source)?;
    let answer = Answer {
        offer: offer.id.clone(),
        offer_digest: sha256_hex(offer_bytes),
        created: now,
        facility: request.facility.clone(),
        kinds: kinds.clone(),
        reveal,
        min_overlap: request.min_overlap,
        pad: request.pad,
        sum,
        commitment: commitment.clone(),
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
        min_overlap: request.min_overlap.max(offer.min_overlap),
        sent: offer.points.len() as u64,
        assets: assets.len() as u64,
        starter_key: offer.starter_key,
        kinds: kinds.clone(),
        reveal,
        sum: send_sum,
        scale: request.scale.unwrap_or(0),
        borrower: offer.borrower.clone(),
        starter_facility: offer.facility.clone(),
        answerer_facility: request.facility.clone(),
        starter_commitment: offer.commitment.clone(),
        answerer_commitment: Some(commitment.clone()),
        rows: None,
    };
    let sent = assets.len() as u64;
    drop(assets);
    Ok(Answered {
        answer: text,
        state: state.to_text(),
        checked,
        kinds,
        assets: sent,
        padded: size as u64,
        sum: send_sum,
        reveal,
        commitment,
        opening,
        offer,
    })
}

// ---- finish ----

/// One of the starter's rows that the answerer's schedule also holds, and the kinds of key it
/// shares.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SharedRow {
    pub row: u32,
    pub kinds: Vec<KeyKind>,
}

/// What the starter learns from an answer.
#[derive(Debug, Clone)]
pub struct Finished {
    /// The answerer's assets that share a key with this side's schedule, or `None` when fewer
    /// than the threshold and so withheld.
    pub count: Option<u64>,
    pub threshold: u64,
    pub by_kind: BTreeMap<String, Option<u64>>,
    pub kinds: Vec<KeyKind>,
    pub my_points: u64,
    /// The answerer's assets, padding included.
    pub their_assets: u64,
    pub answerer_facility: Option<String>,
    pub reveal_asked: bool,
    pub reveal_given: bool,
    /// With consent, this side's shared rows.
    pub shared: Option<Vec<SharedRow>>,
    /// With consent and amounts, what this side advanced against its shared assets.
    pub exposure: Option<u64>,
    /// The decimal places of `exposure`.
    pub scale: u32,
    pub sum_sent: bool,
    pub receipt: Option<String>,
    pub receipt_id: Option<String>,
    pub public_key: Option<String>,
}

fn sign(receipt: &mut Receipt, role: &str, seed: &[u8]) -> Result<(), Error> {
    let id = unhex(&receipt.id, 32, "the receipt's id")?;
    let (public, signature) = crate::proof::sign::sign_in(&signing_domain(role), seed, &id)
        .map_err(|e| Error::Input(format!("cannot sign the receipt: {e}")))?;
    receipt.signatures.push(Signature {
        role: role.to_owned(),
        public,
        signature,
    });
    Ok(())
}

/// Finishes the starter's side: reads the answer, counts the answerer's shared assets and, with a
/// signing key, makes the receipt that tells the answerer the count and carries its encrypted sum.
///
/// # Errors
///
/// [`Error::Mismatch`] for an answer to another offer, [`Error::Expired`] for one that comes too
/// late, and [`Error::InvalidPoint`] and [`Error::Malformed`] for a hostile file.
pub fn finish_answer(
    answer_bytes: &[u8],
    state_bytes: &[u8],
    seed: Option<&[u8]>,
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
    if answer.kinds.iter().any(|k| !state.kinds.contains(k)) {
        return Err(Error::Mismatch(
            "the answer compares on a kind of key the offer does not hold".into(),
        ));
    }
    // Amounts the offer did not ask for would let the answerer choose them, 1, 2, 4 and so on,
    // and read from the total which of its assets matched.
    if answer.sum.is_some() && !state.sum {
        return Err(Error::Mismatch(
            "the answer carries a sum the offer did not ask for (it was made with --no-sum)".into(),
        ));
    }
    if answer.commitment == state.starter_commitment {
        return Err(Error::Mismatch(
            "the answer's commitment is the offer's own: it is not a commitment of its own".into(),
        ));
    }
    if let Some(seed) = seed
        && public_key(seed)? != state.starter_key
    {
        return Err(Error::Input(
            "this signing key is not the one the offer named; finish with the --sign-key the \
             offer was made with"
                .into(),
        ));
    }
    check_distinct(&answer.blinded, "the answer's blinded offer")?;
    check_distinct(&answer.points, "the answer's assets")?;
    validate(&answer.blinded, "the answer's blinded offer", limits)?;

    let both = blind_encoded(&answer.points, "the answer's assets", &state.secret, limits)?;
    let mut offered = answer.blinded.clone();
    offered.sort_unstable();
    let width = answer.kinds.len();
    let mut by_position = vec![0u64; width];
    let chosen: Vec<usize> = both
        .chunks(width)
        .enumerate()
        .filter_map(|(asset, group)| {
            let mut any = false;
            for (position, point) in group.iter().enumerate() {
                if offered.binary_search(point).is_ok() {
                    by_position[position] += 1;
                    any = true;
                }
            }
            any.then_some(asset)
        })
        .collect();
    let count = chosen.len() as u64;
    let threshold = state.min_overlap.max(answer.min_overlap);
    let shown = (count >= threshold).then_some(count);
    // A kind's count below the threshold is withheld as the total is: it could single out an
    // asset as well.
    let by_kind: BTreeMap<String, Option<u64>> = if shown.is_some() {
        answer
            .kinds
            .iter()
            .zip(&by_position)
            .map(|(k, &n)| (k.name().to_owned(), (n >= threshold).then_some(n)))
            .collect()
    } else {
        BTreeMap::new()
    };

    let reveal_given = state.reveal && answer.reveal;
    let (shared, exposure) = match (&state.rows, reveal_given && shown.is_some()) {
        (Some(rows), true) => {
            if rows.positions.len() != answer.blinded.len() {
                return Err(Error::State(
                    "the state's record of the offer does not fit the answer".into(),
                ));
            }
            let mut theirs = both.clone();
            theirs.sort_unstable();
            let mut hits: BTreeMap<u32, BTreeSet<usize>> = BTreeMap::new();
            for (i, point) in answer.blinded.iter().enumerate() {
                let position = rows.positions[i];
                if position == PADDING || theirs.binary_search(point).is_err() {
                    continue;
                }
                let asset = position >> 4;
                if asset as usize >= rows.rows.len() {
                    return Err(Error::State(
                        "the state's record of the offer names a row it does not hold".into(),
                    ));
                }
                hits.entry(asset)
                    .or_default()
                    .insert((position & 15) as usize);
            }
            let exposure = rows.amounts.as_ref().map(|amounts| {
                hits.keys()
                    .map(|&a| amounts.get(a as usize).copied().unwrap_or(0))
                    .sum::<u64>()
            });
            let mut list: Vec<SharedRow> = hits
                .into_iter()
                .map(|(asset, positions)| SharedRow {
                    row: rows.rows[asset as usize],
                    kinds: positions
                        .into_iter()
                        .filter_map(|p| state.kinds.get(p).copied())
                        .collect(),
                })
                .collect();
            list.sort_by_key(|r| r.row);
            (Some(list), exposure)
        }
        _ => (None, None),
    };

    let (receipt, receipt_id, public_key) = match seed {
        Some(seed) => {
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
            let mut receipt = Receipt {
                offer: state.offer.clone(),
                offer_digest: state.offer_digest.clone(),
                answer_digest: sha256_hex(answer_bytes),
                starter_key: state.starter_key,
                created: now,
                borrower: state.borrower.clone(),
                starter_facility: state.starter_facility.clone(),
                answerer_facility: answer.facility.clone(),
                kinds: answer.kinds.clone(),
                threshold,
                withheld: shown.is_none(),
                count: shown,
                by_kind: by_kind.clone(),
                reveal: reveal_given,
                starter_count: shared.as_ref().map(|s| s.len() as u64),
                starter_commitment: state.starter_commitment.clone(),
                answerer_commitment: answer.commitment.clone(),
                sum,
                id: String::new(),
                signatures: Vec::new(),
            }
            .sealed();
            sign(&mut receipt, "starter", seed)?;
            let public = hex(&receipt.signatures[0].public);
            (Some(receipt.to_text()), Some(receipt.id), Some(public))
        }
        None => (None, None, None),
    };
    Ok(Finished {
        count: shown,
        threshold,
        by_kind,
        kinds: answer.kinds.clone(),
        my_points: state.sent,
        their_assets: answer.assets() as u64,
        answerer_facility: answer.facility.clone(),
        reveal_asked: state.reveal,
        reveal_given,
        shared,
        exposure,
        scale: state.scale,
        sum_sent: answer.sum.is_some(),
        receipt,
        receipt_id,
        public_key,
    })
}

/// What the answerer learns from a receipt.
#[derive(Debug, Clone)]
pub struct Settled {
    pub count: Option<u64>,
    pub threshold: u64,
    pub by_kind: BTreeMap<String, Option<u64>>,
    /// What this side advanced against its shared assets, in the unit it encrypted them in.
    pub exposure: Option<u64>,
    pub scale: u32,
    pub sum_sent: bool,
    pub reveal: bool,
    pub starter_count: Option<u64>,
    pub starter_key: String,
    pub receipt_id: String,
    /// The receipt with this side's signature added, when a key was given.
    pub countersigned: Option<String>,
}

/// Whether `signature` is a valid signature of the receipt's id in its role's domain.
fn signed(receipt: &Receipt, signature: &Signature) -> bool {
    unhex(&receipt.id, 32, "the receipt's id").is_ok_and(|id| {
        crate::proof::sign::verify_in(
            &signing_domain(&signature.role),
            &signature.public,
            &id,
            &signature.signature,
        )
        .is_ok()
    })
}

/// Whether a receipt's id is the digest of its facts and the starter signed it with `key`, the
/// key its offer named.
fn check_seal(receipt: &Receipt, key: &[u8; 32]) -> Result<(), Error> {
    if receipt.digest() != receipt.id {
        return Err(Error::Malformed(
            "the receipt's id is not the digest of what it says: it was altered".into(),
        ));
    }
    if &receipt.starter_key != key {
        return Err(Error::Mismatch(
            "the receipt names another starter's key than the offer did".into(),
        ));
    }
    let starter = receipt
        .signatures
        .iter()
        .find(|s| s.role == "starter")
        .ok_or_else(|| Error::Malformed("the receipt is not signed by the starter".into()))?;
    if &starter.public != key {
        return Err(Error::Mismatch(
            "the receipt is signed by another key than the one the offer named".into(),
        ));
    }
    if !signed(receipt, starter) {
        return Err(Error::Malformed(
            "the starter's signature does not match the receipt".into(),
        ));
    }
    Ok(())
}

fn same<T: PartialEq>(found: &T, expected: &T, what: &str) -> Result<(), Error> {
    if found != expected {
        return Err(Error::Mismatch(format!(
            "the receipt's {what} is not what the offer and answer said"
        )));
    }
    Ok(())
}

/// Finishes the answerer's side: checks the starter's receipt against what this side sent and
/// saw, reads its sum and, with a key, countersigns it.
///
/// # Errors
///
/// [`Error::Malformed`] for a receipt that was altered or is not signed; [`Error::Mismatch`] for
/// one that is not for this answer or says something the offer and answer did not; and
/// [`Error::Bound`] for a sum that does not decrypt.
pub fn finish_receipt(
    receipt_bytes: &[u8],
    state_bytes: &[u8],
    seed: Option<&[u8]>,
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
    let mut receipt = Receipt::parse(receipt_bytes)?;
    check_seal(&receipt, &state.starter_key)?;
    let starter_key = hex(&state.starter_key);
    if receipt.signatures.iter().any(|s| s.role == "answerer") {
        return Err(Error::Malformed(
            "the receipt is countersigned already".into(),
        ));
    }
    if receipt.offer != state.offer
        || receipt.offer_digest != state.offer_digest
        || Some(&receipt.answer_digest) != state.answer_digest.as_ref()
    {
        return Err(Error::Mismatch(
            "this receipt is not for the answer this state made".into(),
        ));
    }
    same(&receipt.borrower, &state.borrower, "borrower")?;
    same(
        &receipt.starter_facility,
        &state.starter_facility,
        "starter's facility",
    )?;
    same(
        &receipt.answerer_facility,
        &state.answerer_facility,
        "answerer's facility",
    )?;
    same(&receipt.kinds, &state.kinds, "kinds of key")?;
    same(&receipt.reveal, &state.reveal, "consent to reveal matches")?;
    same(
        &receipt.starter_commitment,
        &state.starter_commitment,
        "starter's commitment",
    )?;
    same(
        &Some(receipt.answerer_commitment.clone()),
        &state.answerer_commitment,
        "answerer's commitment",
    )?;
    // What this side can check of the starter's count without the starter's schedule: the
    // threshold both minimums give, and no more shared assets than it sent, or than the offer
    // held of the starter's. `Receipt::parse` checked the count against the threshold and the
    // counts by kind.
    if receipt.threshold != state.min_overlap {
        return Err(Error::Mismatch(
            "the receipt's threshold is not the larger of the two sides' minimum overlaps".into(),
        ));
    }
    if receipt.count.is_some_and(|c| c > state.assets) {
        return Err(Error::Mismatch(
            "the receipt counts more shared assets than this side sent".into(),
        ));
    }
    if receipt.starter_count.is_some_and(|c| c > state.sent) {
        return Err(Error::Mismatch(
            "the receipt counts more of the starter's assets than its offer held".into(),
        ));
    }
    let shown = receipt.count;
    let exposure = match (&receipt.sum, state.sum, shown) {
        (Some(_), false, _) => {
            return Err(Error::Mismatch(
                "the receipt carries a sum, but this answer sent no amounts".into(),
            ));
        }
        (Some((a, b)), true, Some(_)) => Some(elgamal::decrypt(&state.secret, a, b, limits)?),
        _ => None,
    };
    let countersigned = match seed {
        Some(seed) => {
            sign(&mut receipt, "answerer", seed)?;
            Some(receipt.to_text())
        }
        None => None,
    };
    Ok(Settled {
        count: shown,
        threshold: receipt.threshold,
        by_kind: if shown.is_some() {
            receipt.by_kind.clone()
        } else {
            BTreeMap::new()
        },
        exposure,
        scale: state.scale,
        sum_sent: state.sum,
        reveal: receipt.reveal,
        starter_count: receipt.starter_count,
        starter_key,
        receipt_id: receipt.id.clone(),
        countersigned,
    })
}

// ---- verify ----

/// One check of a receipt.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Check {
    pub name: String,
    pub ok: bool,
    pub message: String,
}

/// What a receipt says and whether it holds.
#[derive(Debug, Clone)]
pub struct Verification {
    pub receipt: Option<Receipt>,
    pub checks: Vec<Check>,
    pub ok: bool,
}

/// Checks a receipt without either schedule: its form, that its id is the digest of its facts,
/// each signature in its role's domain, that the starter signed with the key its offer named, that
/// the two commitments differ, and that the key pinned for each role is the one that signed as it.
pub fn verify(
    bytes: &[u8],
    starter: Option<&[u8; 32]>,
    answerer: Option<&[u8; 32]>,
) -> Verification {
    let mut checks = Vec::new();
    let mut push = |name: &str, ok: bool, message: String| {
        checks.push(Check {
            name: name.to_owned(),
            ok,
            message,
        });
    };
    let receipt = match Receipt::parse(bytes) {
        Ok(r) => {
            push("form", true, "a pledge receipt of this format".into());
            r
        }
        Err(e) => {
            push("form", false, e.to_string());
            return Verification {
                receipt: None,
                ok: false,
                checks,
            };
        }
    };
    let digest_ok = receipt.digest() == receipt.id;
    push(
        "id",
        digest_ok,
        if digest_ok {
            "the id is the digest of what the receipt says".into()
        } else {
            "the id is not the digest of what the receipt says: it was altered".into()
        },
    );
    let distinct = receipt.starter_commitment != receipt.answerer_commitment;
    push(
        "commitments",
        distinct,
        if distinct {
            "each lender committed to its own schedule".into()
        } else {
            "the two commitments are the same: one lender's was copied".into()
        },
    );
    if !receipt.signatures.iter().any(|s| s.role == "starter") {
        push(
            "starter",
            false,
            "the starter did not sign the receipt".into(),
        );
    }
    let mut valid: BTreeMap<&str, [u8; 32]> = BTreeMap::new();
    for signature in &receipt.signatures {
        let named = signature.role != "starter" || signature.public == receipt.starter_key;
        let ok = digest_ok && named && signed(&receipt, signature);
        if ok {
            valid.insert(signature.role.as_str(), signature.public);
        }
        push(
            &signature.role,
            ok,
            if ok {
                format!(
                    "signed by the {} with key {}",
                    signature.role,
                    hex(&signature.public)
                )
            } else if !named {
                format!(
                    "the starter signed with key {}, not the key its offer named, {}",
                    hex(&signature.public),
                    hex(&receipt.starter_key)
                )
            } else {
                format!(
                    "the {}'s signature (key {}) does not match the receipt",
                    signature.role,
                    hex(&signature.public)
                )
            },
        );
    }
    for (role, pinned) in [("starter", starter), ("answerer", answerer)] {
        let Some(key) = pinned else { continue };
        let ok = valid.get(role) == Some(key);
        push(
            &format!("{role}_key"),
            ok,
            if ok {
                format!("the {role} signed with key {}", hex(key))
            } else {
                format!("key {} did not sign as the {role}", hex(key))
            },
        );
    }
    let ok = checks.iter().all(|c| c.ok);
    Verification {
        receipt: Some(receipt),
        checks,
        ok,
    }
}

#[cfg(test)]
mod tests;

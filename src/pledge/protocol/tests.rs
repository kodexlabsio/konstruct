use std::collections::BTreeSet;

use sha2::{Digest, Sha256, Sha512};

use super::*;
use crate::handshake::group::Deadline;
use crate::pledge::normalise::{check_digit, key_text, normalise};
use crate::pledge::schedule::Kinds;

const NOW: u64 = 1_800_000_000;
const SEED_A: [u8; 32] = [7u8; 32];
const SEED_B: [u8; 32] = [8u8; 32];
const DIGEST: [u8; 32] = [3u8; 32];

fn source() -> Source<'static> {
    Source {
        digest: &DIGEST,
        binding: "{\"keys\": [[\"vin\", [\"vin\"]]]}",
    }
}

fn public(seed: &[u8; 32]) -> [u8; 32] {
    crate::proof::sign::public_key(seed).unwrap()
}

fn limits() -> Limits {
    Limits {
        deadline: Deadline::after(600),
        threads: 2,
    }
}

/// A synthetic North American VIN with a valid check digit.
fn vin(serial: u32) -> String {
    let mut body = format!("1ZZAB12C0Z{serial:07}").into_bytes();
    body[8] = check_digit(&body) as u8;
    String::from_utf8(body).unwrap()
}

/// A schedule of VINs and, beside each, an asset tag, with an amount for each row.
fn book(serials: &[u32], tags: &[Option<String>], amounts: &[i64]) -> Schedule {
    Schedule {
        specs: vec![KeyKind::Vin, KeyKind::Generic],
        fields: vec![
            vec![serials.iter().map(|&s| vin(s)).collect()],
            vec![tags.iter().map(|t| t.clone().unwrap_or_default()).collect()],
        ],
        kinds: Kinds::One(crate::pledge::normalise::AssetKind::Vehicle),
        advanced: Some(amounts.to_vec()),
        rows: serials.len(),
    }
}

fn vins_only(serials: &[u32]) -> Schedule {
    let amounts: Vec<i64> = serials.iter().map(|&s| 1000 + i64::from(s)).collect();
    let mut b = book(serials, &vec![None; serials.len()], &amounts);
    b.specs.truncate(1);
    b.fields.truncate(1);
    b
}

fn offer_request(reveal: bool) -> OfferRequest {
    OfferRequest {
        borrower: Some("Borrower One".into()),
        facility: Some("Warehouse line A".into()),
        sum: true,
        reveal,
        scale: 0,
        pad: 10,
        min_overlap: 1,
        valid_for: 3600,
        starter_key: public(&SEED_A),
    }
}

fn answer_request(reveal: bool) -> AnswerRequest {
    AnswerRequest {
        facility: Some("Warehouse line B".into()),
        reveal,
        scale: Some(2),
        pad: 10,
        min_overlap: 1,
    }
}

struct Run {
    offered: Offered,
    answered: Answered,
    finished: Finished,
}

fn run(a: &Schedule, b: &Schedule, reveal_a: bool, reveal_b: bool) -> Run {
    let offered = offer(&offer_request(reveal_a), a, source(), &limits(), NOW).unwrap();
    let answered = answer(
        offered.offer.as_bytes(),
        &answer_request(reveal_b),
        b,
        source(),
        &limits(),
        NOW + 10,
    )
    .unwrap();
    let finished = finish_answer(
        answered.answer.as_bytes(),
        offered.state.as_bytes(),
        Some(&SEED_A),
        &limits(),
        NOW + 20,
    )
    .unwrap();
    Run {
        offered,
        answered,
        finished,
    }
}

/// The plain computation: each schedule's keys by row, and the rows of `b` sharing a key with `a`.
fn keys_by_row(s: &Schedule) -> Vec<BTreeSet<String>> {
    (0..s.rows)
        .map(|row| {
            s.specs
                .iter()
                .enumerate()
                .filter_map(|(p, kind)| {
                    let fields: Vec<&str> = s.fields[p].iter().map(|c| c[row].as_str()).collect();
                    normalise(*kind, &fields)
                        .ok()
                        .map(|n| key_text(*kind, &n.fields))
                })
                .collect()
        })
        .collect()
}

fn plain(a: &Schedule, b: &Schedule) -> (Vec<usize>, Vec<usize>) {
    let ka = keys_by_row(a);
    let kb = keys_by_row(b);
    let all_a: BTreeSet<&String> = ka.iter().flatten().collect();
    let all_b: BTreeSet<&String> = kb.iter().flatten().collect();
    let shared_b = (0..b.rows)
        .filter(|&r| kb[r].iter().any(|k| all_a.contains(k)))
        .collect();
    let shared_a = (0..a.rows)
        .filter(|&r| ka[r].iter().any(|k| all_b.contains(k)))
        .collect();
    (shared_a, shared_b)
}

#[test]
fn the_count_is_of_the_answerers_shared_assets_and_matches_a_plain_computation() {
    let a = vins_only(&(0..40).collect::<Vec<_>>());
    let b = vins_only(&(25..70).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let (_, shared_b) = plain(&a, &b);
    assert_eq!(r.finished.count, Some(shared_b.len() as u64));
    assert_eq!(r.finished.count, Some(15));
    assert_eq!(r.finished.by_kind.get("vin"), Some(&Some(15)));
    assert!(r.finished.shared.is_none(), "no list without consent");
}

#[test]
fn an_asset_with_several_keys_counts_once_and_a_second_key_still_matches() {
    // Rows 0 to 9 of each book carry the same VIN and the same tag; rows 10 to 14 of b were given
    // other VINs but keep a's tags, as a re-numbered asset would; the rest share nothing.
    let a_serials: Vec<u32> = (0..20).collect();
    let a_tags: Vec<Option<String>> = (0..20).map(|i| Some(format!("TAG-{i}"))).collect();
    let b_serials: Vec<u32> = (0..10).chain(500..505).chain(900..910).collect();
    let b_tags: Vec<Option<String>> = (0..15)
        .map(|i| Some(format!("tag-{i}")))
        .chain((0..10).map(|i| Some(format!("other-{i}"))))
        .collect();
    let a = book(&a_serials, &a_tags, &[100; 20]);
    let b_amounts: Vec<i64> = (0..25).map(|i| 1000 * (i + 1)).collect();
    let b = book(&b_serials, &b_tags, &b_amounts);
    let r = run(&a, &b, true, true);
    let (shared_a, shared_b) = plain(&a, &b);
    assert_eq!(shared_b.len(), 15);
    assert_eq!(
        r.finished.count,
        Some(15),
        "assets, not keys (25 keys are shared)"
    );
    assert_eq!(r.finished.by_kind.get("vin"), Some(&Some(10)));
    assert_eq!(r.finished.by_kind.get("generic"), Some(&Some(15)));
    let rows: Vec<usize> = r
        .finished
        .shared
        .as_ref()
        .unwrap()
        .iter()
        .map(|s| s.row as usize - 1)
        .collect();
    assert_eq!(rows, shared_a);
    assert_eq!(r.finished.exposure, Some(100 * shared_a.len() as u64));
    // The answerer reads its own total over its shared assets.
    let settled = finish_receipt(
        r.finished.receipt.as_ref().unwrap().as_bytes(),
        r.answered.state.as_bytes(),
        Some(&SEED_B),
        &limits(),
        NOW + 30,
    )
    .unwrap();
    let expected: i64 = shared_b.iter().map(|&i| b_amounts[i]).sum();
    assert_eq!(settled.exposure, Some(expected as u64));
    assert_eq!(settled.count, Some(15));
    assert_eq!(settled.starter_count, Some(shared_a.len() as u64));
}

#[test]
fn one_shared_asset_is_shown_at_a_minimum_of_one() {
    let a = vins_only(&[1, 2, 3]);
    let b = vins_only(&[3, 4, 5, 6]);
    let r = run(&a, &b, false, false);
    assert_eq!(r.finished.count, Some(1));
    let none = run(&a, &vins_only(&[10, 11]), false, false);
    assert_eq!(none.finished.count, None, "zero is below a minimum of one");
}

#[test]
fn the_list_needs_both_sides_consent() {
    let a = vins_only(&(0..12).collect::<Vec<_>>());
    let b = vins_only(&(6..20).collect::<Vec<_>>());
    // Asked and refused: no list, and the receipt says so.
    let refused = run(&a, &b, true, false);
    assert!(refused.finished.reveal_asked && !refused.finished.reveal_given);
    assert!(refused.finished.shared.is_none());
    let receipt = Receipt::parse(refused.finished.receipt.as_ref().unwrap().as_bytes()).unwrap();
    assert!(!receipt.reveal && receipt.starter_count.is_none());
    // Consent to what was not asked is refused.
    let offered = offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    let err = answer(
        offered.offer.as_bytes(),
        &answer_request(true),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Mismatch(_)));
    // Both: the list is the starter's own shared rows.
    let both = run(&a, &b, true, true);
    let rows: Vec<u32> = both
        .finished
        .shared
        .unwrap()
        .iter()
        .map(|s| s.row)
        .collect();
    assert_eq!(rows, (7..=12).collect::<Vec<u32>>());
    let receipt = Receipt::parse(both.finished.receipt.as_ref().unwrap().as_bytes()).unwrap();
    assert!(receipt.reveal);
    assert_eq!(receipt.starter_count, Some(6));
}

#[test]
fn no_kind_of_key_in_common_is_refused() {
    let a = vins_only(&[1]);
    let mut b = book(&[1], &[Some("x".into())], &[1]);
    b.specs.remove(0);
    b.fields.remove(0);
    let offered = offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    let err = answer(
        offered.offer.as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Mismatch(m) if m.contains("no kind of key")));
}

#[test]
fn a_receipt_verifies_and_countersigned_names_both_keys() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let receipt = r.finished.receipt.clone().unwrap();
    let (public_a, public_b) = (public(&SEED_A), public(&SEED_B));
    assert!(verify(receipt.as_bytes(), Some(&public_a), None).ok);
    let pinned_other = verify(receipt.as_bytes(), Some(&public_b), None);
    assert!(
        !pinned_other.ok,
        "a receipt signed by another key is refused"
    );
    let settled = finish_receipt(
        receipt.as_bytes(),
        r.answered.state.as_bytes(),
        Some(&SEED_B),
        &limits(),
        NOW + 30,
    )
    .unwrap();
    let countersigned = settled.countersigned.unwrap();
    let checked = verify(countersigned.as_bytes(), Some(&public_a), Some(&public_b));
    assert!(checked.ok, "{:?}", checked.checks);
    assert_eq!(checked.receipt.unwrap().signatures.len(), 2);
}

#[test]
fn a_tampered_receipt_is_refused_with_the_reason() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let receipt = r.finished.receipt.clone().unwrap();
    // A count changed: the id no longer covers it.
    let altered = receipt
        .replace("\"count\": 5", "\"count\": 6")
        .replace("\"vin\": 5", "\"vin\": 6");
    assert_ne!(altered, receipt);
    let checked = verify(altered.as_bytes(), None, None);
    assert!(!checked.ok);
    assert!(checked.checks.iter().any(|c| c.name == "id" && !c.ok));
    let err = finish_receipt(
        altered.as_bytes(),
        r.answered.state.as_bytes(),
        None,
        &limits(),
        NOW + 30,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Malformed(m) if m.contains("altered")));
    // Altered, sealed again and signed by the starter's own key: the answerer checks the facts
    // against what it saw.
    let mut forged = Receipt::parse(receipt.as_bytes()).unwrap();
    forged.borrower = Some("Someone else".into());
    forged.signatures.clear();
    let mut forged = forged.sealed();
    sign(&mut forged, "starter", &SEED_A).unwrap();
    let err = finish_receipt(
        forged.to_text().as_bytes(),
        r.answered.state.as_bytes(),
        None,
        &limits(),
        NOW + 30,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Mismatch(m) if m.contains("borrower")));
    // A signature bent by one bit.
    let mut bent = Receipt::parse(receipt.as_bytes()).unwrap();
    bent.signatures[0].signature[0] ^= 1;
    let checked = verify(bent.to_text().as_bytes(), None, None);
    assert!(checked.checks.iter().any(|c| c.name == "starter" && !c.ok));
}

#[test]
fn a_tampered_offer_or_answer_is_refused_with_the_reason() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let offered = offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    // An offer whose points repeat one.
    let mut doc = Offer::parse(offered.offer.as_bytes()).unwrap();
    doc.points[1] = doc.points[0];
    let err = answer(
        doc.to_text().as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::InvalidPoint(m) if m.contains("repeats")));
    // An offer with a point off the curve.
    let mut doc = Offer::parse(offered.offer.as_bytes()).unwrap();
    doc.points[0] = [0xff; 32];
    let err = answer(
        doc.to_text().as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::InvalidPoint(_)));
    // An answer whose blinded offer was changed after it was made.
    let answered = answer(
        offered.offer.as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap();
    let mut doc = Answer::parse(answered.answer.as_bytes()).unwrap();
    doc.blinded[0] = [0u8; 32];
    let err = finish_answer(
        doc.to_text().as_bytes(),
        offered.state.as_bytes(),
        None,
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::InvalidPoint(m) if m.contains("identity")));
    // An answer to another offer.
    let other = offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    let err = finish_answer(
        answered.answer.as_bytes(),
        other.state.as_bytes(),
        None,
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Mismatch(_)));
    // An answer that claims a second kind of key: its amounts are no longer one per asset.
    let mut doc = Answer::parse(answered.answer.as_bytes()).unwrap();
    doc.kinds.push(KeyKind::Generic);
    assert!(matches!(
        Answer::parse(doc.to_text().as_bytes()),
        Err(Error::Malformed(_))
    ));
}

/// Every encoding of an identifier a file could hold by mistake: the raw text, the normalised key
/// and its hashes, and its unblinded point.
fn leaks(text: &str, raw: &[String], keys: &[String]) -> Option<String> {
    let mut needles: Vec<Vec<u8>> = raw.iter().map(|r| r.as_bytes().to_vec()).collect();
    for key in keys {
        needles.push(key.as_bytes().to_vec());
        needles.push(Sha256::digest(key.as_bytes()).to_vec());
        needles.push(Sha512::digest(key.as_bytes()).to_vec());
        needles.push(group::id_point(key).compress().to_bytes().to_vec());
    }
    let doc: serde_json::Value = serde_json::from_str(text).unwrap();
    let mut blobs: Vec<Vec<u8>> = vec![text.as_bytes().to_vec()];
    for (_, v) in doc.as_object().unwrap() {
        if let Some(s) = v.as_str()
            && let Ok(bytes) = crate::handshake::base64::decode(s, usize::MAX / 2, "x")
        {
            blobs.extend(bytes.chunks(32).map(<[u8]>::to_vec));
        }
    }
    for needle in &needles {
        let hexed = hex(needle);
        for blob in &blobs {
            if blob == needle
                || (needle.len() >= 8 && blob.windows(needle.len()).any(|w| w == needle.as_slice()))
                || String::from_utf8_lossy(blob).contains(&hexed)
            {
                return Some(String::from_utf8_lossy(needle).into_owned());
            }
        }
    }
    None
}

#[test]
fn no_file_a_lender_sends_and_no_receipt_holds_an_identifier() {
    let a = vins_only(&(0..30).collect::<Vec<_>>());
    let b = vins_only(&(20..50).collect::<Vec<_>>());
    let r = run(&a, &b, true, true);
    let raw: Vec<String> = (0..50).map(vin).collect();
    let keys: Vec<String> = raw
        .iter()
        .map(|v| key_text(KeyKind::Vin, &normalise(KeyKind::Vin, &[v]).unwrap().fields))
        .collect();
    let settled = finish_receipt(
        r.finished.receipt.as_ref().unwrap().as_bytes(),
        r.answered.state.as_bytes(),
        Some(&SEED_B),
        &limits(),
        NOW + 30,
    )
    .unwrap();
    for (name, text) in [
        ("offer", &r.offered.offer),
        ("answer", &r.answered.answer),
        ("receipt", r.finished.receipt.as_ref().unwrap()),
        (
            "countersigned receipt",
            settled.countersigned.as_ref().unwrap(),
        ),
    ] {
        assert_eq!(
            leaks(text, &raw, &keys),
            None,
            "the {name} holds an identifier"
        );
    }
}

#[test]
fn shuffles_hide_the_order_of_rows_and_padding_hides_the_size() {
    let a = vins_only(&(0..7).collect::<Vec<_>>());
    let b = vins_only(&(0..7).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let offer = Offer::parse(r.offered.offer.as_bytes()).unwrap();
    assert_eq!(
        offer.points.len(),
        10,
        "seven keys padded to a bucket of ten"
    );
    let answer = Answer::parse(r.answered.answer.as_bytes()).unwrap();
    assert_eq!(answer.assets(), 10);
    assert_eq!(r.finished.count, Some(7));
    // The same schedule offered twice gives unrelated points.
    let again = super::offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    let again = Offer::parse(again.offer.as_bytes()).unwrap();
    let first: BTreeSet<_> = offer.points.iter().collect();
    assert!(again.points.iter().all(|p| !first.contains(p)));
}

#[test]
fn a_commitment_opens_only_to_its_schedule_read_as_it_was() {
    let offer_id = "00".repeat(16);
    let (commitment, opening) = commit("starter", &offer_id, source()).unwrap();
    let opened = |role: &str, offer: &str, source: Source<'_>| {
        opens(&commitment, &opening, role, offer, source).unwrap()
    };
    assert!(opened("starter", &offer_id, source()));
    let other_file = Source {
        digest: &[4u8; 32],
        ..source()
    };
    assert!(!opened("starter", &offer_id, other_file));
    // The same file read with another key's column, another scale or another column of amounts.
    let other_reading = Source {
        binding: "{\"keys\": [[\"vin\", [\"chassis\"]]]}",
        ..source()
    };
    assert!(!opened("starter", &offer_id, other_reading));
    // The other role, or another check.
    assert!(!opened("answerer", &offer_id, source()));
    assert!(!opened("starter", &"11".repeat(16), source()));
    let (other, _) = commit("starter", &offer_id, source()).unwrap();
    assert_ne!(other, commitment, "a fresh opening each time");
    assert!(opens(&commitment, "zz", "starter", &offer_id, source()).is_err());
}

#[test]
fn amounts_past_the_bound_are_refused_before_anything_is_encrypted() {
    let a = vins_only(&[1, 2]);
    let mut b = vins_only(&[1, 2]);
    b.advanced = Some(vec![i64::try_from(MAX_SUM).unwrap(), 1]);
    let offered = offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    let err = answer(
        offered.offer.as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Bound(_)));
    // Without amounts the same schedule is answered, and the receipt carries no sum.
    let mut request = answer_request(false);
    request.scale = None;
    let answered = answer(
        offered.offer.as_bytes(),
        &request,
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap();
    assert!(!answered.sum);
}

#[test]
fn an_answer_that_carries_a_sum_the_offer_did_not_ask_for_is_refused() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(0..10).collect::<Vec<_>>());
    let mut request = offer_request(false);
    request.sum = false;
    let offered = offer(&request, &a, source(), &limits(), NOW).unwrap();
    let answered = answer(
        offered.offer.as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap();
    assert!(!answered.sum);
    // A hostile answerer adds amounts of 1, 2, 4, ... so the total it decrypts names the assets
    // that matched.
    let mut doc = Answer::parse(answered.answer.as_bytes()).unwrap();
    let (_, public_bytes) = elgamal::keygen().unwrap();
    let public = group::decode(&public_bytes, "the key", 0).unwrap();
    let values: Vec<u64> = (0..doc.assets()).map(|i| 1u64 << i).collect();
    let (first, second) = elgamal::encrypt_all(&public, &values, &limits()).unwrap();
    doc.sum = Some(SumPart {
        scale: 0,
        public: public_bytes,
    });
    doc.first = first;
    doc.second = second;
    let err = finish_answer(
        doc.to_text().as_bytes(),
        offered.state.as_bytes(),
        Some(&SEED_A),
        &limits(),
        NOW + 20,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Mismatch(m) if m.contains("sum")));
}

#[test]
fn a_label_that_could_reorder_or_hide_text_is_refused() {
    let a = vins_only(&[1]);
    for bad in ["Borrower\u{202e}One", "Bor\u{200b}rower", "a\u{2029}b"] {
        let mut request = offer_request(false);
        request.borrower = Some(bad.into());
        assert!(matches!(
            offer(&request, &a, source(), &limits(), NOW),
            Err(Error::Input(_))
        ));
    }
}

/// A receipt made by whoever saw the offer and the answer: sealed and signed with its own key.
fn forged_by(
    receipt: &str,
    seed: &[u8; 32],
    name_own_key: bool,
    change: impl FnOnce(&mut Receipt),
) -> String {
    let mut forged = Receipt::parse(receipt.as_bytes()).unwrap();
    change(&mut forged);
    if name_own_key {
        forged.starter_key = public(seed);
    }
    forged.signatures.clear();
    let mut forged = forged.sealed();
    sign(&mut forged, "starter", seed).unwrap();
    forged.to_text()
}

#[test]
fn the_answerer_countersigns_only_a_receipt_the_offers_key_signed_and_keeps_its_state() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let receipt = r.finished.receipt.clone().unwrap();
    let offer = Offer::parse(r.offered.offer.as_bytes()).unwrap();
    assert_eq!(
        offer.starter_key,
        public(&SEED_A),
        "the offer names the starter's key"
    );
    let settle = |text: &str| {
        finish_receipt(
            text.as_bytes(),
            r.answered.state.as_bytes(),
            Some(&SEED_B),
            &limits(),
            NOW + 30,
        )
    };
    // Every fact as it was, signed by another key, naming the starter's or its own.
    for name_own_key in [false, true] {
        let forged = forged_by(&receipt, &[9u8; 32], name_own_key, |_| {});
        assert!(
            matches!(settle(&forged), Err(Error::Mismatch(m)) if m.contains("key")),
            "a receipt another key signed was countersigned"
        );
        assert!(!verify(forged.as_bytes(), None, None).ok || name_own_key);
        assert!(!verify(forged.as_bytes(), Some(&public(&SEED_A)), None).ok);
    }
    // The answerer's state is untouched by a refusal: the real receipt still settles.
    assert!(settle(&receipt).is_ok());
    // The starter cannot sign with another key than the one its offer named.
    let err = finish_answer(
        r.answered.answer.as_bytes(),
        r.offered.state.as_bytes(),
        Some(&[9u8; 32]),
        &limits(),
        NOW + 20,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Input(m) if m.contains("the offer named")));
}

#[test]
fn a_signature_is_bound_to_its_role() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let settled = finish_receipt(
        r.finished.receipt.as_ref().unwrap().as_bytes(),
        r.answered.state.as_bytes(),
        Some(&SEED_B),
        &limits(),
        NOW + 30,
    )
    .unwrap();
    let text = settled.countersigned.unwrap();
    let (public_a, public_b) = (public(&SEED_A), public(&SEED_B));
    assert!(verify(text.as_bytes(), Some(&public_a), Some(&public_b)).ok);
    // Pinned the wrong way round: each key signed, but not as the role it is pinned for.
    let swapped_pins = verify(text.as_bytes(), Some(&public_b), Some(&public_a));
    assert!(!swapped_pins.ok);
    assert!(
        swapped_pins
            .checks
            .iter()
            .any(|c| c.name == "starter_key" && !c.ok)
    );
    assert!(
        swapped_pins
            .checks
            .iter()
            .any(|c| c.name == "answerer_key" && !c.ok)
    );
    // The role labels swapped: neither signature holds in the other role's domain.
    let mut swapped = Receipt::parse(text.as_bytes()).unwrap();
    for s in &mut swapped.signatures {
        s.role = if s.role == "starter" {
            "answerer"
        } else {
            "starter"
        }
        .into();
    }
    swapped.starter_key = public_b;
    let swapped = swapped.sealed();
    let checked = verify(
        swapped.to_text().as_bytes(),
        Some(&public_b),
        Some(&public_a),
    );
    assert!(!checked.ok, "{:?}", checked.checks);
    assert!(checked.checks.iter().any(|c| c.name == "starter" && !c.ok));
    assert!(checked.checks.iter().any(|c| c.name == "answerer" && !c.ok));
    // A lender that is both sides, or a starter's signature copied as the countersignature: the
    // starter's signature of this very id does not hold as the answerer's.
    let mut copied = Receipt::parse(r.finished.receipt.as_ref().unwrap().as_bytes()).unwrap();
    let mut countersignature = copied.signatures[0].clone();
    countersignature.role = "answerer".into();
    copied.signatures.push(countersignature);
    let checked = verify(
        copied.to_text().as_bytes(),
        Some(&public_a),
        Some(&public_a),
    );
    assert!(!checked.ok, "{:?}", checked.checks);
    assert!(checked.checks.iter().any(|c| c.name == "starter" && c.ok));
    assert!(checked.checks.iter().any(|c| c.name == "answerer" && !c.ok));
}

#[test]
fn equal_commitments_are_refused() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let offered = offer(&offer_request(false), &a, source(), &limits(), NOW).unwrap();
    let answered = answer(
        offered.offer.as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap();
    assert_ne!(
        answered.commitment, offered.commitment,
        "each role commits apart"
    );
    // An answer that copies the offer's commitment as its own.
    let mut doc = Answer::parse(answered.answer.as_bytes()).unwrap();
    doc.commitment = offered.commitment.clone();
    let err = finish_answer(
        doc.to_text().as_bytes(),
        offered.state.as_bytes(),
        Some(&SEED_A),
        &limits(),
        NOW,
    )
    .unwrap_err();
    assert!(matches!(err, Error::Mismatch(m) if m.contains("commitment")));
    // A receipt that names one commitment twice.
    let r = run(&a, &b, false, false);
    let copied = forged_by(r.finished.receipt.as_ref().unwrap(), &SEED_A, false, |f| {
        f.answerer_commitment = f.starter_commitment.clone();
    });
    let checked = verify(copied.as_bytes(), Some(&public(&SEED_A)), None);
    assert!(
        checked
            .checks
            .iter()
            .any(|c| c.name == "commitments" && !c.ok)
    );
    assert!(!checked.ok);
}

#[test]
fn the_answerer_checks_what_it_can_of_the_count_before_countersigning() {
    let a = vins_only(&(0..10).collect::<Vec<_>>());
    let b = vins_only(&(5..15).collect::<Vec<_>>());
    let r = run(&a, &b, false, false);
    let receipt = r.finished.receipt.clone().unwrap();
    let settle = |text: &str| {
        finish_receipt(
            text.as_bytes(),
            r.answered.state.as_bytes(),
            Some(&SEED_B),
            &limits(),
            NOW + 30,
        )
    };
    type Change = Box<dyn Fn(&mut Receipt)>;
    let cases: Vec<(&str, Change)> = vec![
        // More shared assets than the answerer sent (ten).
        (
            "more shared assets",
            Box::new(|f| {
                f.count = Some(11);
                f.by_kind.insert("vin".into(), Some(11));
            }),
        ),
        // A threshold other than the larger of the two minimums (both one).
        (
            "threshold",
            Box::new(|f| {
                f.threshold = 2;
            }),
        ),
    ];
    for (reason, change) in cases {
        let forged = forged_by(&receipt, &SEED_A, false, |f| change(f));
        let err = settle(&forged).unwrap_err();
        assert!(
            matches!(&err, Error::Mismatch(m) if m.contains(reason)),
            "{reason}: {err:?}"
        );
    }
    // More of the starter's assets than its offer held, with both sides' consent to count them.
    let r = run(&a, &b, true, true);
    let forged = forged_by(r.finished.receipt.as_ref().unwrap(), &SEED_A, false, |f| {
        f.starter_count = Some(1000);
    });
    let err = finish_receipt(
        forged.as_bytes(),
        r.answered.state.as_bytes(),
        None,
        &limits(),
        NOW + 30,
    )
    .unwrap_err();
    assert!(
        matches!(&err, Error::Mismatch(m) if m.contains("more of the starter")),
        "{err:?}"
    );
}

#[test]
fn a_kind_whose_count_is_below_the_threshold_is_withheld() {
    // Ten shared assets by VIN, two of them by tag too, at a minimum of three.
    let serials: Vec<u32> = (0..10).collect();
    let tags: Vec<Option<String>> = (0..10)
        .map(|i| (i < 2).then(|| format!("tag-{i}")))
        .collect();
    let a = book(&serials, &tags, &[100; 10]);
    let b = book(&serials, &tags, &[200; 10]);
    let mut request = offer_request(false);
    request.min_overlap = 3;
    let offered = offer(&request, &a, source(), &limits(), NOW).unwrap();
    let answered = answer(
        offered.offer.as_bytes(),
        &answer_request(false),
        &b,
        source(),
        &limits(),
        NOW,
    )
    .unwrap();
    let finished = finish_answer(
        answered.answer.as_bytes(),
        offered.state.as_bytes(),
        Some(&SEED_A),
        &limits(),
        NOW,
    )
    .unwrap();
    assert_eq!(finished.count, Some(10));
    assert_eq!(finished.by_kind.get("vin"), Some(&Some(10)));
    assert_eq!(
        finished.by_kind.get("generic"),
        Some(&None),
        "two is below three"
    );
    let receipt = Receipt::parse(finished.receipt.as_ref().unwrap().as_bytes()).unwrap();
    assert_eq!(receipt.by_kind.get("generic"), Some(&None));
    let settled = finish_receipt(
        finished.receipt.as_ref().unwrap().as_bytes(),
        answered.state.as_bytes(),
        None,
        &limits(),
        NOW,
    )
    .unwrap();
    assert_eq!(settled.by_kind.get("generic"), Some(&None));
}

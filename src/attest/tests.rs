//! The attest engine end to end: records sealed and refused, measures against a plain count, the
//! ledger built, read back only as written and refused when changed, drift, the sample drawn again
//! from its seed and checked by its paths, and the files a hostile party could hand over.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use serde_json::{Value, json};

use super::files::{self, MAX_RECORD_BYTES};
use super::ledger::{self, Excluded, Ledger};
use super::record::{self, MAX_AMOUNT_CENTS, measured, open, seal};
use super::sample::{self, Expected, Selection};
use crate::guard::refs::{Format, render};
use crate::handshake::group::Deadline;
use crate::proof::sign;

const KEY: [u8; 32] = [7u8; 32];
const SEED: &[u8] = b"the committee, 2027-01-06";
const MADE: &str = "2027-01-05T00:00:00.000000Z";

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("konstruct-attest-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn definition(name: &str, digest: char, money: bool) -> Value {
    let mut d = json!({"name": name, "status": "approved", "fact": format!("term:{name}"),
                       "digest": digest.to_string().repeat(64)});
    if money {
        d["unit"] = json!("currency");
    }
    d
}

fn shown(value: f64) -> String {
    render(value, Format::Auto)
}

/// An ask receipt: `amounts` traced numbers on r1 (revenue, in a currency, one row each), a
/// count on r2, a percentage of the two, and `refused` numbers the guard refused.
fn ask(amounts: &[f64], refused: usize) -> Value {
    let mut numbers: Vec<Value> = amounts
        .iter()
        .enumerate()
        .map(|(i, v)| {
            json!({"text": shown(*v), "reference": format!("r1.revenue[{}]", i + 1), "value": v,
                   "results": ["r1"]})
        })
        .collect();
    numbers.push(json!({"text": "40", "reference": "r2", "value": 40, "results": ["r2"]}));
    let first = amounts.first().copied().unwrap_or(0.0);
    numbers.push(json!({"text": render(first / 40.0, Format::Percent(1)),
                        "reference": "r1.revenue[1] / r2 | percent", "value": first / 40.0,
                        "results": ["r1", "r2"]}));
    json!({
        "format_version": 1,
        "question": "What was revenue?",
        "status": if refused == 0 { "verified" } else { "unverified" },
        "numbers": numbers,
        "refused": (0..refused).map(|i| json!({"text": i.to_string(), "reason": "by hand"})).collect::<Vec<_>>(),
        "results": [
            {"id": "r1", "sql": "select revenue from orders", "keys": ["revenue"],
             "rows": amounts.iter().map(|a| json!([a])).collect::<Vec<_>>(),
             "definitions": [definition("Revenue", 'a', true)]},
            {"id": "r2", "sql": "select count(*) as orders from orders", "keys": ["orders"],
             "rows": [[40]], "definitions": [definition("Orders", 'b', false)]},
        ],
        "cited": ["r1", "r2"],
    })
}

/// A crew receipt: the Lead's briefing restates the Analyst's number, a claim the guard struck,
/// and a claim reading a result the receipt does not hold.
fn crew() -> Value {
    let revenue =
        json!({"text": "2,400.50", "reference": "r1", "value": 2400.5, "results": ["r1"]});
    json!({
        "format_version": 1,
        "kind": "ask",
        "request": "What was revenue?",
        "status": "briefed",
        "briefing": [
            {"id": "c3", "status": "passed", "numbers": [revenue], "results": ["r1"], "reasons": ["r1 states it"]},
        ],
        "reports": [{"role": "analyst", "claims": [
            {"id": "c1", "status": "passed", "numbers": [revenue], "results": ["r1"], "reasons": ["ok"]},
            {"id": "c2", "status": "struck", "numbers": [],
             "results": [], "reasons": ["[not verified: 2,400] is not a number Konstruct computed: by hand"]},
            {"id": "c4", "status": "struck", "numbers": [{"text": "1", "reference": "r9", "value": 1, "results": ["r9"]}],
             "results": [], "reasons": ["`x.y` is not a relation or column the graph holds"]},
        ]}],
        "results": [{"id": "r1", "agent": "analyst", "keys": ["revenue"], "rows": [[2400.5]],
                     "definitions": [definition("Revenue", 'a', true)]}],
    })
}

fn agent() -> Value {
    json!({"format_version": 1, "task": "rename", "status": "passed",
           "verification": {"passed": true}, "patch": "--- a/x.sql\n+++ b/x.sql\n",
           "results": [{"id": "a1", "definitions": [definition("Orders", 'b', false)]}]})
}

fn sealed(kind: &str, issued: &str, body: &Value) -> Vec<u8> {
    seal(kind, issued, &serde_json::to_string(body).unwrap())
        .unwrap()
        .into_bytes()
}

fn write(dir: &Path, name: &str, bytes: &[u8]) -> PathBuf {
    let path = dir.join(name);
    std::fs::write(&path, bytes).unwrap();
    path
}

/// A directory of records: asks, a crew and an agent across the fourth quarter, and one in
/// January, outside it.
fn records(dir: &Path) {
    write(
        dir,
        "a.json",
        &sealed(
            "ask",
            "2026-10-02T09:00:00.000000Z",
            &ask(&[100.0, 250.25], 0),
        ),
    );
    write(
        dir,
        "b.json",
        &sealed("ask", "2026-11-15T12:00:00.500000Z", &ask(&[10.0], 2)),
    );
    write(
        dir,
        "c.json",
        &sealed("crew", "2026-12-01T08:00:00.000000Z", &crew()),
    );
    write(
        dir,
        "d.json",
        &sealed("agent", "2026-12-20T17:30:00.000000Z", &agent()),
    );
    write(
        dir,
        "e.json",
        &sealed("ask", "2027-01-03T10:00:00.000000Z", &ask(&[5.0], 0)),
    );
}

fn deadline() -> Deadline {
    Deadline::after(60)
}

fn build_made(dir: &Path, created: &str, now: Option<&HashMap<String, String>>) -> Ledger {
    let (head, runs) = ledger::assemble(
        &[dir.to_owned()],
        &deadline(),
        "2026-10-01",
        "2026-12-31",
        created,
        now,
    )
    .unwrap();
    ledger::sign(head, runs, &KEY).unwrap()
}

fn build(dir: &Path, now: Option<&HashMap<String, String>>) -> Ledger {
    build_made(dir, MADE, now)
}

fn failed(checks: Vec<ledger::Check>) -> Vec<&'static str> {
    checks
        .into_iter()
        .filter(|c| !c.ok)
        .map(|c| c.name)
        .collect()
}

fn checks_hold(ledger: &Ledger, pinned: Option<&[u8; 32]>) -> Vec<&'static str> {
    let mut checks = ledger::structure_checks(ledger);
    checks.extend(ledger::signature_checks(
        &ledger.head,
        &ledger.id,
        &ledger.signed,
        pinned,
    ));
    failed(checks)
}

fn receipts_fail(ledger: &Ledger, dir: &Path) -> Vec<&'static str> {
    failed(ledger::receipt_checks(ledger, &[dir.to_owned()], &deadline()).unwrap())
}

/// The ledger of `runs` under `head`, its totals, count and root made again and signed with `key`,
/// as the ledger's maker can.
fn rebuilt(head: &ledger::Head, runs: Vec<record::Run>, key: &[u8]) -> Ledger {
    let mut head = head.clone();
    head.totals = ledger::Totals::of(&runs).unwrap();
    head.included = runs.len() as u64;
    let tree = super::tree::Tree::new(runs.iter().map(ledger::leaf).collect()).unwrap();
    head.leaves = tree.leaves() as u64;
    head.root = tree.sealed();
    ledger::sign(head, runs, key).unwrap()
}

// ---- records ----

#[test]
fn a_record_round_trips_and_its_digest_covers_every_byte() {
    let bytes = sealed("ask", "2026-12-11T10:00:00.000000Z", &ask(&[1.0], 0));
    let record = open(&bytes).unwrap();
    assert_eq!(
        (record.kind.as_str(), record.issued.as_str()),
        ("ask", "2026-12-11T10:00:00.000000Z")
    );
    assert_eq!(
        record::trailing_digest(&bytes),
        Some(record.digest.as_str())
    );
    // A figure changed in the run or in its measured part, the kind or time changed, or the layout
    // rewritten: refused.
    let text = String::from_utf8(bytes.clone()).unwrap();
    for bent in [
        text.replace("\"value\":1.0", "\"value\":2.0"),
        text.replacen("\"text\":\"1\"", "\"text\":\"2\"", 1),
        text.replace("\"kind\": \"ask\"", "\"kind\": \"crew\""),
        text.replace("10:00:00.000000Z", "10:00:01.000000Z"),
        text.replacen("{\"format\": ", "{ \"format\": ", 1),
    ] {
        assert_ne!(bent, text);
        assert!(open(bent.as_bytes()).is_err(), "{bent}");
    }
    assert!(seal("tool", "2026-12-11T10:00:00.000000Z", "{}").is_err());
    assert!(seal("ask", "2026-12-11", "{}").is_err());
    assert!(seal("ask", "2026-12-11T10:00:00Z", "{}").is_err());
    assert!(seal("ask", "2026-12-11T10:00:00.000000Z", "[1]").is_err());
}

#[test]
fn a_measured_part_that_is_not_its_receipts_is_refused_even_with_a_new_digest() {
    let bytes = sealed("ask", "2026-12-11T10:00:00.000000Z", &ask(&[1.0], 0));
    let record = open(&bytes).unwrap();
    // The measured part changed and the digest made again over it, as anyone who can write the
    // file can: the receipt it seals no longer gives it.
    let bent = record
        .open_text
        .replacen("\"text\":\"1\"", "\"text\":\"9\"", 1);
    let digest = record::digest_of("ask", &record.issued, &bent, &record.sealed);
    let text = String::from_utf8(bytes)
        .unwrap()
        .replacen(&record.open_text, &bent, 1)
        .replace(&record.digest, &digest);
    let error = open(text.as_bytes()).unwrap_err().to_string();
    assert!(
        error.contains("measured part is not what its receipt says"),
        "{error}"
    );
}

#[test]
fn a_record_with_a_key_given_twice_or_unknown_is_refused() {
    let bytes = sealed("ask", "2026-12-11T10:00:00.000000Z", &ask(&[1.0], 0));
    let text = String::from_utf8(bytes).unwrap();
    // The run gives "status" twice: one reader would see "verified", another "refused".
    let twice = text.replacen("\"status\":", "\"status\":\"refused\",\"status\":", 1);
    let error = open(twice.as_bytes()).unwrap_err().to_string();
    assert!(error.contains("given twice"), "{error}");
    let unknown = text.replacen("\"open\": ", "\"extra\": 1, \"open\": ", 1);
    let error = open(unknown.as_bytes()).unwrap_err().to_string();
    assert!(error.contains("holds the key \"extra\""), "{error}");
}

#[test]
fn a_label_that_could_hide_text_is_refused() {
    let mut body = ask(&[1.0], 0);
    body["status"] = json!("verified\u{202e}deifirev");
    let error = seal(
        "ask",
        "2026-12-11T10:00:00.000000Z",
        &serde_json::to_string(&body).unwrap(),
    )
    .unwrap_err();
    assert!(
        error.to_string().contains("could hide or reorder"),
        "{error}"
    );
    let mut body = ask(&[1.0], 0);
    body["results"][0]["definitions"][0]["name"] = json!("Reve\u{200b}nue");
    assert!(
        seal(
            "ask",
            "2026-12-11T10:00:00.000000Z",
            &serde_json::to_string(&body).unwrap()
        )
        .is_err()
    );
}

#[test]
fn a_secret_is_taken_out_of_the_value_tree_and_the_record_stays_json() {
    let mut body = ask(&[1.0], 0);
    // A secret beside a quote and a brace: redacting the text would cut through them.
    body["question"] = json!("token ghp_abcdefghijklmnopqrstuvwxyz0123 \"} and api_key=\"x\\\"y\"");
    body["note password=\"hunter2\""] = json!("key sk-ant-abcdefghijklmnop");
    let bytes = sealed("ask", "2026-11-15T12:00:00.000000Z", &body);
    let text = String::from_utf8(bytes.clone()).unwrap();
    for secret in [
        "ghp_abcdefghijklmnopqrstuvwxyz0123",
        "hunter2",
        "sk-ant-abcdefghijklmnop",
    ] {
        assert!(!text.contains(secret), "{text}");
    }
    assert!(text.contains("[REDACTED]"));
    assert!(open(&bytes).is_ok());
}

#[test]
fn measures_are_what_a_plain_count_of_the_receipt_gives() {
    let run = measured(&sealed(
        "ask",
        "2026-11-15T12:00:00.000000Z",
        &ask(&[100.0, 250.25], 3),
    ))
    .unwrap();
    // Four numbers in the answer (two amounts, a count, a percentage) and three refused.
    assert_eq!((run.stated, run.traced, run.refused), (7, 4, 3));
    assert_eq!((run.accepted, run.rejected, run.capped), (0, 0, 0));
    // The amounts are at stake; the count and the percentage are not.
    assert_eq!(run.stake, 35_025);
    assert_eq!(
        run.definitions
            .iter()
            .map(|d| d.name.as_str())
            .collect::<Vec<_>>(),
        ["Orders", "Revenue"]
    );
    let crew = measured(&sealed("crew", "2026-12-01T08:00:00.000000Z", &crew())).unwrap();
    // The briefing's number restates the Analyst's: one number, at stake once. With the number
    // reading a result the receipt does not hold and the guard's refusal, three are stated.
    assert_eq!((crew.stated, crew.traced, crew.refused), (3, 1, 1));
    assert_eq!((crew.accepted, crew.rejected), (2, 2));
    assert_eq!(crew.stake, 240_050);
    let agent = measured(&sealed("agent", "2026-12-20T17:30:00.000000Z", &agent())).unwrap();
    assert_eq!((agent.stated, agent.traced, agent.stake), (0, 0, 0));
    assert_eq!(agent.definitions.len(), 1);
    // A receipt missing what its kind holds is refused, not measured as nothing.
    let mut bare = ask(&[1.0], 0);
    bare.as_object_mut().unwrap().remove("numbers");
    assert!(
        seal(
            "ask",
            "2026-12-11T10:00:00.000000Z",
            &serde_json::to_string(&bare).unwrap()
        )
        .is_err()
    );
}

#[test]
fn a_restated_claim_or_number_and_a_repeated_refusal_count_once() {
    let mut body = crew();
    // The same claim given twice, and the guard's refusal of the same number in two claims.
    let again = body["reports"][0]["claims"][1].clone();
    body["reports"][0]["claims"]
        .as_array_mut()
        .unwrap()
        .push(again);
    body["briefing"].as_array_mut().unwrap().push(json!(
        {"id": "c5", "status": "struck", "numbers": [], "results": [],
         "reasons": ["[not verified: 2,400] is not a number Konstruct computed: by hand"]}
    ));
    let run = measured(&sealed("crew", "2026-12-01T08:00:00.000000Z", &body)).unwrap();
    assert_eq!((run.stated, run.refused, run.rejected), (3, 1, 3));
    assert_eq!(run.stake, 240_050);
}

#[test]
fn the_stake_follows_the_format_the_guard_parses_not_the_words_of_a_reference() {
    // A column whose name holds "percent" is an amount; `| pct` makes a percentage.
    let body = json!({
        "status": "verified", "refused": [], "cited": [],
        "numbers": [
            {"reference": "r1.percent_paid", "text": "100", "results": ["r1"]},
            {"reference": "r1.percent_paid / r2 | pct", "text": "250.0%", "results": ["r1", "r2"]},
        ],
        "results": [
            {"id": "r1", "keys": ["percent_paid"], "rows": [[100]], "definitions": [definition("Paid", 'a', true)]},
            {"id": "r2", "keys": ["n"], "rows": [[40]], "definitions": []},
        ],
    });
    let run = measured(&sealed("ask", "2026-11-15T12:00:00.000000Z", &body)).unwrap();
    assert_eq!((run.stated, run.traced), (2, 2));
    assert_eq!(run.stake, 10_000);
}

#[test]
fn a_number_that_is_not_its_cell_is_not_traced() {
    let mut body = ask(&[100.0], 0);
    // The text shown is not the referenced cell, written in its format.
    body["numbers"][0]["text"] = json!("999");
    let run = measured(&sealed("ask", "2026-11-15T12:00:00.000000Z", &body)).unwrap();
    assert_eq!((run.stated, run.traced, run.stake), (3, 2, 0));
    // A reference to a row the receipt does not keep is not traced either.
    let mut body = ask(&[100.0], 0);
    body["numbers"][0]["reference"] = json!("r1.revenue[7]");
    let run = measured(&sealed("ask", "2026-11-15T12:00:00.000000Z", &body)).unwrap();
    assert_eq!(run.traced, 2);
}

#[test]
fn a_huge_amount_is_capped_and_the_run_kept() {
    let run = measured(&sealed(
        "ask",
        "2026-11-15T12:00:00.000000Z",
        &ask(&[1e40, 5.0], 0),
    ))
    .unwrap();
    assert_eq!(run.capped, 1);
    assert_eq!(run.stake, MAX_AMOUNT_CENTS + 500);
}

// ---- the ledger ----

#[test]
fn a_ledger_measures_the_period_and_reads_back_only_as_written() {
    let dir = scratch("ledger");
    records(&dir);
    write(&dir, "junk.json", b"{\"not\": \"a record\"}");
    write(&dir, "notes.txt", b"not a record, not counted");
    let ledger = build(&dir, None);
    let head = &ledger.head;
    assert_eq!(
        (head.found, head.included, head.outside, head.excluded.len()),
        (6, 4, 1, 1)
    );
    assert_eq!(head.excluded[0].file, "junk.json");
    assert_eq!(head.excluded[0].reason, "malformed");
    assert!(head.excluded[0].sha256.is_some());
    let t = &head.totals;
    assert_eq!((t.runs, t.ask, t.crew, t.agent), (4, 2, 1, 1));
    assert_eq!(
        (t.stated, t.traced, t.refused),
        (4 + 5 + 3, 4 + 3 + 1, 2 + 1)
    );
    assert_eq!((t.accepted, t.rejected), (2, 2));
    assert_eq!(t.stake, 35_025 + 1000 + 240_050);
    assert_eq!(
        t.rates(),
        [
            Some("0.6667".into()),
            Some("0.2500".into()),
            Some("0.5000".into())
        ]
    );
    assert!(checks_hold(&ledger, Some(&sign::public_key(&KEY).unwrap())).is_empty());
    let text = ledger.to_text();
    assert_eq!(ledger::parse(text.as_bytes()).unwrap(), ledger);
    // The runs are ordered by time, so the order of the files does not matter.
    let issued: Vec<&str> = ledger.runs.iter().map(|r| r.issued.as_str()).collect();
    assert!(issued.windows(2).all(|w| w[0] <= w[1]));
}

#[test]
fn a_ledger_in_another_form_or_with_a_reason_of_its_own_is_refused() {
    let dir = scratch("form");
    records(&dir);
    write(&dir, "junk.json", b"{}");
    let text = build(&dir, None).to_text();
    for bent in [
        text.replacen("\"found\": 6", "\"found\":6", 1),
        text.replacen("\"found\": 6,", "\"found\": 6,\n  \"found\": 6,", 1),
        text.replacen("\"found\": 6,", "\"found\": 6,\n  \"note\": \"x\",", 1),
        text.replace("\n}\n", "\n}"),
        text.replacen(
            "\"reason\": \"malformed\"",
            "\"reason\": \"tampered with\"",
            1,
        ),
        text.replacen("\"reason\": \"malformed\"", "\"reason\": \"link\"", 1),
    ] {
        assert_ne!(bent, text);
        assert!(ledger::parse(bent.as_bytes()).is_err(), "{bent}");
    }
}

#[test]
fn a_changed_total_a_removed_leaf_or_a_reordered_leaf_is_found() {
    let dir = scratch("tamper");
    records(&dir);
    let ledger = build(&dir, None);
    let mut bent = ledger.clone();
    bent.head.totals.refused -= 1;
    assert!(checks_hold(&bent, None).contains(&"totals"));
    assert!(checks_hold(&bent, None).contains(&"id"));
    let mut removed = ledger.clone();
    removed.runs.remove(1);
    let failed = checks_hold(&removed, None);
    assert!(
        failed.contains(&"count") && failed.contains(&"root"),
        "{failed:?}"
    );
    let mut moved = ledger.clone();
    moved.runs.swap(0, 1);
    assert!(checks_hold(&moved, None).contains(&"count"));
    // A run's measures changed, with the totals changed to match: the root no longer holds.
    let mut lied = ledger.clone();
    lied.runs[1].refused = 0;
    lied.head.totals = ledger::Totals::of(&lied.runs).unwrap();
    assert!(checks_hold(&lied, None).contains(&"root"));
    // Re-signed by someone else after the change: the signature holds, the pinned signer does not.
    let resigned = ledger::sign(lied.head.clone(), lied.runs.clone(), &[9u8; 32]).unwrap();
    let pinned = sign::public_key(&KEY).unwrap();
    let failed = checks_hold(&resigned, Some(&pinned));
    assert!(
        failed.contains(&"signer") && !failed.contains(&"signature"),
        "{failed:?}"
    );
}

#[test]
fn a_run_issued_after_the_ledger_was_made_does_not_hold() {
    let dir = scratch("created");
    records(&dir);
    let ledger = build(&dir, None);
    // The time of making moved before runs it holds, and signed again.
    let mut early = ledger.head.clone();
    early.created = "2026-11-01T00:00:00.000000Z".into();
    let early = ledger::sign(early, ledger.runs.clone(), &KEY).unwrap();
    assert_eq!(checks_hold(&early, None), ["created"]);
    // Made before its period began.
    let mut before = ledger.head.clone();
    before.created = "2026-09-30T00:00:00.000000Z".into();
    let before = rebuilt(&before, Vec::new(), &KEY);
    assert!(checks_hold(&before, None).contains(&"created"));
    assert!(
        ledger::assemble(
            std::slice::from_ref(&dir),
            &deadline(),
            "2026-10-01",
            "2026-12-31",
            "2026-09-30T00:00:00.000000Z",
            None
        )
        .is_err()
    );
    // Records issued after the ledger is made, while its files are read, are left out as late.
    let made = build_made(&dir, "2026-11-20T00:00:00.000000Z", None);
    let late: Vec<&str> = made
        .head
        .excluded
        .iter()
        .map(|e| e.reason.as_str())
        .collect();
    assert_eq!(late, ["late", "late"]);
    assert!(checks_hold(&made, None).is_empty());
    assert!(receipts_fail(&made, &dir).is_empty());
}

#[test]
fn unpinned_and_the_digests_then_are_recomputed_from_the_runs() {
    let dir = scratch("drift-checked");
    records(&dir);
    let now: HashMap<String, String> = HashMap::from([("term:Revenue".into(), "c".repeat(64))]);
    let ledger = build(&dir, Some(&now));
    assert!(checks_hold(&ledger, None).is_empty());
    let resigned = |head: ledger::Head| ledger::sign(head, ledger.runs.clone(), &KEY).unwrap();
    let mut head = ledger.head.clone();
    head.unpinned += 3;
    assert_eq!(checks_hold(&resigned(head), None), ["drift"]);
    let mut head = ledger.head.clone();
    head.drift[0].then = "f".repeat(64);
    assert_eq!(checks_hold(&resigned(head), None), ["drift"]);
    let mut head = ledger.head.clone();
    head.drift.remove(0);
    head.drift.push(ledger.head.drift[0].clone());
    assert_eq!(checks_hold(&resigned(head), None), ["drift"]);
    let mut head = ledger.head.clone();
    head.drift_checked = false;
    assert_eq!(checks_hold(&resigned(head), None), ["drift"]);
}

#[test]
fn every_record_left_out_is_counted_and_the_receipts_recompute_each_leaf() {
    let dir = scratch("receipts");
    records(&dir);
    let ledger = build(&dir, None);
    assert!(receipts_fail(&ledger, &dir).is_empty());
    // A copy of a record the ledger holds is the same record, accounted for.
    write(
        &dir,
        "copy.json",
        &std::fs::read(dir.join("a.json")).unwrap(),
    );
    assert!(receipts_fail(&ledger, &dir).is_empty());
    std::fs::remove_file(dir.join("copy.json")).unwrap();
    // A record of the period made before the ledger, added since, is reported as missing from it.
    write(
        &dir,
        "late.json",
        &sealed("ask", "2026-12-30T10:00:00.000000Z", &ask(&[1.0], 0)),
    );
    assert_eq!(receipts_fail(&ledger, &dir), ["complete"]);
    // One issued after the ledger was made is not covered by it, which is no failure.
    std::fs::remove_file(dir.join("late.json")).unwrap();
    write(
        &dir,
        "later.json",
        &sealed("ask", "2027-01-06T10:00:00.000000Z", &ask(&[1.0], 0)),
    );
    let checks = ledger::receipt_checks(&ledger, std::slice::from_ref(&dir), &deadline()).unwrap();
    assert!(checks.iter().all(|c| c.ok));
    std::fs::remove_file(dir.join("later.json")).unwrap();
    // A record replaced by another with the same name is not the one the ledger signed.
    write(
        &dir,
        "a.json",
        &sealed("ask", "2026-10-02T09:00:00.000000Z", &ask(&[999.0], 0)),
    );
    let failed = receipts_fail(&ledger, &dir);
    assert!(failed.contains(&"receipts"), "{failed:?}");
}

#[test]
fn a_run_moved_into_the_files_left_out_is_not_complete() {
    let dir = scratch("dropped");
    records(&dir);
    let ledger = build(&dir, None);
    let at = ledger.runs.iter().position(|r| r.rejected > 0).unwrap();
    let mut runs = ledger.runs.clone();
    let struck = runs.remove(at);
    let file_sha = crate::handshake::sha256_hex(&std::fs::read(dir.join("c.json")).unwrap());
    for (sha, reason) in [
        (file_sha.clone(), "malformed"),
        (file_sha, "duplicate"),
        (struck.receipt.clone(), "late"),
    ] {
        let mut head = ledger.head.clone();
        head.excluded.push(Excluded {
            file: "c.json".into(),
            sha256: Some(sha),
            reason: reason.into(),
        });
        // The ledger's maker drops the struck run, lists it as left out and signs again: it holds
        // on its own, and not against the records.
        let dropped = rebuilt(&head, runs.clone(), &KEY);
        assert!(checks_hold(&dropped, None).is_empty(), "{reason}");
        let failed = receipts_fail(&dropped, &dir);
        assert!(failed.contains(&"complete"), "{reason}: {failed:?}");
    }
}

#[test]
fn a_file_left_out_is_checked_against_its_reason() {
    let dir = scratch("reasons");
    records(&dir);
    write(&dir, "garbage.json", b"{\"format\": \"konstruct-run\",");
    write(
        &dir,
        "copy.json",
        &std::fs::read(dir.join("a.json")).unwrap(),
    );
    let ledger = build(&dir, None);
    let reasons: Vec<(&str, &str)> = ledger
        .head
        .excluded
        .iter()
        .map(|e| (e.file.as_str(), e.reason.as_str()))
        .collect();
    assert_eq!(
        reasons,
        [("copy.json", "duplicate"), ("garbage.json", "malformed")]
    );
    assert!(receipts_fail(&ledger, &dir).is_empty());
    // The reasons swapped: each file left out is not what the ledger says.
    let mut head = ledger.head.clone();
    head.excluded[0].reason = "malformed".into();
    head.excluded[1].reason = "duplicate".into();
    let swapped = ledger::sign(head, ledger.runs.clone(), &KEY).unwrap();
    let failed = receipts_fail(&swapped, &dir);
    assert!(failed.contains(&"excluded"), "{failed:?}");
    // A file the ledger does not account for, which cannot be dated, is not complete.
    let ledger = build(&dir, None);
    write(&dir, "more.json", b"[]");
    assert_eq!(receipts_fail(&ledger, &dir), ["complete"]);
}

#[test]
fn a_tampered_record_is_left_out_with_its_reason() {
    let dir = scratch("tampered");
    records(&dir);
    let text = std::fs::read_to_string(dir.join("a.json")).unwrap();
    write(&dir, "a.json", text.replace("250.25", "25.25").as_bytes());
    write(
        &dir,
        "copy.json",
        &std::fs::read(dir.join("b.json")).unwrap(),
    );
    let ledger = build(&dir, None);
    let reasons: Vec<(&str, &str)> = ledger
        .head
        .excluded
        .iter()
        .map(|e| (e.file.as_str(), e.reason.as_str()))
        .collect();
    assert_eq!(ledger.head.found, 6);
    assert_eq!(ledger.head.included, 3);
    assert!(reasons.contains(&("a.json", "malformed")), "{reasons:?}");
    assert!(
        reasons.contains(&("b.json", "duplicate")) || reasons.contains(&("copy.json", "duplicate")),
        "{reasons:?}"
    );
}

#[test]
fn drift_names_the_runs_whose_definition_changed_since() {
    let dir = scratch("drift");
    records(&dir);
    let now: HashMap<String, String> = HashMap::from([
        ("term:Revenue".into(), "c".repeat(64)),
        ("term:Orders".into(), "b".repeat(64)),
    ]);
    let ledger = build(&dir, Some(&now));
    assert!(ledger.head.drift_checked);
    let drifted: Vec<(u64, &str)> = ledger
        .head
        .drift
        .iter()
        .map(|d| (d.run, d.definition.as_str()))
        .collect();
    // Revenue changed: the two asks and the crew rested on it; Orders did not change.
    assert_eq!(drifted, [(0, "Revenue"), (1, "Revenue"), (2, "Revenue")]);
    // A definition that is gone drifts to nothing.
    let gone: HashMap<String, String> = HashMap::from([("term:Revenue".into(), "a".repeat(64))]);
    let (drift, unpinned) = ledger::drift(&ledger.runs, &gone);
    assert_eq!(unpinned, 0);
    assert!(
        drift
            .iter()
            .all(|d| d.definition == "Orders" && d.now.is_none())
    );
    assert!(!build(&dir, None).head.drift_checked);
}

// ---- sampling ----

fn sample_of(
    text: &str,
    dir: &Path,
    selection: Selection,
    size: u64,
    seed: &[u8],
    full: bool,
) -> sample::Sample {
    sample::make(
        text.as_bytes(),
        &[dir.to_owned()],
        &deadline(),
        selection,
        size,
        seed,
        full,
    )
    .unwrap()
}

fn sample_fails(s: &sample::Sample, expected: Expected<'_>) -> Vec<&'static str> {
    let (read, head) = sample::parse(s.to_text().as_bytes()).unwrap();
    failed(sample::checks(&read, &head, None, expected))
}

#[test]
fn a_sample_is_drawn_again_from_its_seed_and_checked_by_its_paths() {
    let dir = scratch("sample");
    records(&dir);
    let ledger = build(&dir, None);
    let text = ledger.to_text();
    for selection in [Selection::Value, Selection::Uniform] {
        let one = sample_of(&text, &dir, selection, 3, SEED, false);
        let two = sample_of(&text, &dir, selection, 3, SEED, false);
        assert_eq!(one, two);
        assert!(!one.items.is_empty());
        let written = one.to_text();
        let (read, head) = sample::parse(written.as_bytes()).unwrap();
        let pinned = sign::public_key(&KEY).unwrap();
        let expected = Expected {
            seed: Some(SEED),
            ledger: Some(&ledger.id),
        };
        let failed: Vec<_> = sample::checks(&read, &head, Some(&pinned), expected)
            .into_iter()
            .filter(|c| !c.ok)
            .collect();
        assert!(failed.is_empty(), "{failed:?}");
        let other = sample_of(&text, &dir, selection, 3, b"another seed of sixteen", false);
        assert_eq!(other.size, 3);
    }
    // By value, the crew run (the largest stake) is always drawn.
    let by_value = sample_of(&text, &dir, Selection::Value, 3, SEED, false);
    assert!(by_value.items.iter().any(|i| i.run.kind == "crew"));
}

#[test]
fn a_sample_opens_the_measured_part_and_the_whole_record_only_when_asked() {
    let dir = scratch("sample-open");
    records(&dir);
    let text = build(&dir, None).to_text();
    let measured_only = sample_of(&text, &dir, Selection::Uniform, 4, SEED, false).to_text();
    // No SQL, no question, no patch, no row that no number cites.
    for withheld in [
        "select revenue",
        "select count",
        "What was revenue?",
        "+++ b/x.sql",
        "\\\"rows\\\"",
    ] {
        assert!(!measured_only.contains(withheld), "{withheld}");
    }
    let full = sample_of(&text, &dir, Selection::Uniform, 4, SEED, true);
    assert!(full.items.iter().all(|i| i.record.is_some()));
    assert!(sample_fails(&full, Expected::default()).is_empty());
    let mut bent = full.clone();
    let mut record = bent.items[0].record.take().unwrap();
    record.push(b' ');
    bent.items[0].record = Some(record);
    assert_eq!(sample_fails(&bent, Expected::default()), ["runs"]);
}

#[test]
fn a_short_seed_another_seed_or_another_ledger_is_refused() {
    let dir = scratch("sample-seed");
    records(&dir);
    let ledger = build(&dir, None);
    let text = ledger.to_text();
    let error = sample::make(
        text.as_bytes(),
        std::slice::from_ref(&dir),
        &deadline(),
        Selection::Uniform,
        2,
        b"short",
        false,
    )
    .unwrap_err();
    assert!(error.to_string().contains("16 to 256 bytes"), "{error}");
    let made = sample_of(&text, &dir, Selection::Uniform, 2, SEED, false);
    let mut short = made.clone();
    short.seed = b"short".to_vec();
    assert!(sample_fails(&short, Expected::default()).contains(&"draw"));
    let seed = Expected {
        seed: Some(b"the committee, 2027-01-07"),
        ledger: None,
    };
    assert_eq!(sample_fails(&made, seed), ["seed"]);
    // One key signs a second ledger of the period: a sample of it is not one of the ledger held.
    let other = build_made(&dir, "2027-01-06T00:00:00.000000Z", None);
    let of_other = sample_of(&other.to_text(), &dir, Selection::Uniform, 2, SEED, false);
    let held = Expected {
        seed: Some(SEED),
        ledger: Some(&ledger.id),
    };
    assert!(sample_fails(&made, held).is_empty());
    assert_eq!(sample_fails(&of_other, held), ["ledger"]);
}

#[test]
fn a_changed_sample_is_refused() {
    let dir = scratch("sample-bent");
    records(&dir);
    let text = build(&dir, None).to_text();
    let made = sample_of(&text, &dir, Selection::Value, 2, SEED, false);
    let none = Expected::default();
    let mut seed = made.clone();
    seed.seed = b"chosen by the maker".to_vec();
    assert!(sample_fails(&seed, none).contains(&"draw"));
    let mut measures = made.clone();
    measures.items[0].run.refused += 1;
    assert!(sample_fails(&measures, none).contains(&"runs"));
    let mut path = made.clone();
    if let Some(step) = path.items[0].path.first_mut() {
        step.totals[0] += 1;
    }
    assert!(sample_fails(&path, none).contains(&"runs"));
    let mut open = made.clone();
    open.items[0].open.push(' ');
    assert!(sample_fails(&open, none).contains(&"runs"));
    let mut dropped = made.clone();
    dropped.items.pop();
    assert!(sample_fails(&dropped, none).contains(&"draw"));
    let bent = made.to_text().replacen("\"size\": 2", "\"size\":2", 1);
    assert!(sample::parse(bent.as_bytes()).is_err());
}

#[test]
fn a_ledger_that_does_not_hold_is_not_sampled() {
    let dir = scratch("sample-refused");
    records(&dir);
    let mut ledger = build(&dir, None);
    ledger.head.totals.stated += 1;
    let make = |size| {
        sample::make(
            ledger.to_text().as_bytes(),
            std::slice::from_ref(&dir),
            &deadline(),
            Selection::Uniform,
            size,
            SEED,
            false,
        )
    };
    let error = make(2).unwrap_err();
    assert!(error.to_string().contains("does not hold"), "{error}");
    assert!(make(0).is_err());
}

// ---- hostile files ----

#[test]
fn a_link_a_device_a_pipe_and_an_oversized_file_are_left_out_with_their_codes() {
    let dir = scratch("hostile");
    records(&dir);
    let outside = scratch("hostile-outside");
    write(
        &outside,
        "secret.json",
        &sealed("ask", "2026-11-01T00:00:00.000000Z", &ask(&[1e6], 0)),
    );
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(outside.join("secret.json"), dir.join("link.json")).unwrap();
        std::os::unix::fs::symlink("/dev/zero", dir.join("device.json")).unwrap();
        let fifo = std::ffi::CString::new(dir.join("pipe.json").to_str().unwrap()).unwrap();
        assert_eq!(unsafe { libc::mkfifo(fifo.as_ptr(), 0o600) }, 0);
        // A second name for a record, which may be a file the ledger was not given.
        std::fs::hard_link(outside.join("secret.json"), dir.join("hard.json")).unwrap();
    }
    let big = std::fs::File::create(dir.join("big.json")).unwrap();
    big.set_len(MAX_RECORD_BYTES + 1).unwrap();
    let ledger = build(&dir, None);
    let reason = |name: &str| -> String {
        ledger
            .head
            .excluded
            .iter()
            .find(|e| e.file == name)
            .map(|e| e.reason.clone())
            .unwrap_or_default()
    };
    assert_eq!(reason("big.json"), "too_large");
    #[cfg(unix)]
    {
        assert_eq!(reason("link.json"), "link");
        assert_eq!(reason("device.json"), "link");
        assert_eq!(reason("hard.json"), "link");
        assert_eq!(reason("pipe.json"), "not_regular");
        assert_eq!(ledger.head.found, 10);
        // Each is accounted for against the records, as the ledger left it out.
        assert!(receipts_fail(&ledger, &dir).is_empty());
        // A device named directly is visited as not a regular file.
        let mut codes = Vec::new();
        files::gather(&[PathBuf::from("/dev/zero")], &deadline(), |f| {
            codes.push(f.bytes.unwrap_err());
            Ok(())
        })
        .unwrap();
        assert_eq!(codes, ["not_regular"]);
        // A directory named through a link is refused whole.
        std::os::unix::fs::symlink(&dir, outside.join("runs")).unwrap();
        assert!(files::gather(&[outside.join("runs")], &deadline(), |_| Ok(())).is_err());
    }
    assert_eq!(ledger.head.included, 4);
}

#[test]
fn the_reading_stops_at_its_deadline_and_at_the_bytes_of_all_records() {
    let dir = scratch("deadline");
    records(&dir);
    assert!(matches!(
        files::gather(std::slice::from_ref(&dir), &Deadline::after(0), |_| Ok(())),
        Err(super::Error::Deadline)
    ));
    let size = std::fs::metadata(dir.join("a.json")).unwrap().len();
    assert!(matches!(
        files::gather_within(&[dir], &deadline(), size + 1, |_| Ok(())),
        Err(super::Error::TooLarge(m)) if m.contains("in all")
    ));
}

#[cfg(unix)]
#[test]
fn a_record_is_written_new_into_a_private_folder_never_through_a_link() {
    use std::os::unix::fs::PermissionsExt as _;
    let dir = scratch("write");
    let mode = |p: &Path| std::fs::metadata(p).unwrap().permissions().mode() & 0o777;
    std::fs::create_dir(dir.join("runs")).unwrap();
    std::fs::set_permissions(dir.join("runs"), std::fs::Permissions::from_mode(0o755)).unwrap();
    let path = files::write_record(&dir, "r.json", b"{}\n").unwrap();
    assert_eq!(path, dir.join("runs").join("r.json"));
    assert_eq!((mode(&dir.join("runs")), mode(&path)), (0o700, 0o600));
    // A name taken is not written over.
    assert!(files::write_record(&dir, "r.json", b"[]\n").is_err());
    assert_eq!(std::fs::read(&path).unwrap(), b"{}\n");
    // Neither the output folder nor runs/ in it may be a link.
    let elsewhere = scratch("write-elsewhere");
    let linked = scratch("write-linked");
    std::os::unix::fs::symlink(&elsewhere, linked.join("out")).unwrap();
    assert!(files::write_record(&linked.join("out"), "r.json", b"{}\n").is_err());
    std::os::unix::fs::symlink(&elsewhere, linked.join("runs")).unwrap();
    assert!(files::write_record(&linked, "r.json", b"{}\n").is_err());
    assert!(std::fs::read_dir(&elsewhere).unwrap().next().is_none());
    // A link where the record would go is not followed.
    let fresh = scratch("write-fresh");
    std::fs::create_dir(fresh.join("runs")).unwrap();
    std::os::unix::fs::symlink(elsewhere.join("x"), fresh.join("runs").join("r.json")).unwrap();
    assert!(files::write_record(&fresh, "r.json", b"{}\n").is_err());
    assert!(!elsewhere.join("x").exists());
}

#[test]
fn rates_round_half_up_and_amounts_read_back() {
    assert_eq!(super::rate(1, 3).as_deref(), Some("0.3333"));
    assert_eq!(super::rate(2, 3).as_deref(), Some("0.6667"));
    assert_eq!(super::rate(1, 8).as_deref(), Some("0.1250"));
    assert_eq!(super::rate(5, 5).as_deref(), Some("1.0000"));
    assert_eq!(super::rate(0, 0), None);
    for cents in [
        0u128,
        5,
        100,
        123_456_789,
        MAX_AMOUNT_CENTS * 100_000 * 1_000_000,
    ] {
        assert_eq!(super::cents_of(&super::cents_text(cents)), Some(cents));
    }
    for bad in ["1", "1.5", "01.00", "-1.00", "1.000", "a.bc", ".00"] {
        assert_eq!(super::cents_of(bad), None, "{bad}");
    }
}

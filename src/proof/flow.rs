//! The whole protocol end to end, and what each tampering does to it.

use proptest::prelude::*;
use serde_json::{Value as Json, json};

use super::audit::{Options, audit, request};
use super::commit::{commit, open};
use super::tree::{Kind, Node, Tree, climb};
use super::value::{Leaf, SourceRow, Value};

pub(super) const BLIND: [u8; 32] = [7u8; 32];

/// What the composed formula of `body()` gives, as the Python side derives it.
pub(super) fn derived() -> Json {
    json!({
        "aggregates": [
            {"function": "SUM", "share": "payments.amount"},
            {"function": "COUNT", "share": "1"}
        ],
        "result": "$0",
        "predicates": ["payments.status <> 'returned'"],
    })
}

/// An audit as the Python side runs it: with the derivation of `body()`.
pub(super) fn audited(proof: &str, key: Option<&str>) -> Json {
    let derived = derived();
    audit(
        proof,
        &Options {
            expected_key: key,
            accept: &[],
            derived: Some(&derived),
        },
    )
}

/// The checks of openings as the Python side runs them: with the derivation of `body()`, and
/// accepting the categories in `accept`.
pub(super) fn opened(proof: &str, request: &str, openings: &str, accept: &[String]) -> Json {
    let derived = derived();
    super::audit::check_openings(
        proof,
        request,
        openings,
        &Options {
            expected_key: None,
            accept,
            derived: Some(&derived),
        },
    )
}

fn rows(count: i64) -> Vec<Json> {
    (1..=count)
        .map(|i| {
            let status = if i % 5 == 0 { "returned" } else { "paid" };
            json!({
                "rows": [{"relation": "main.payments", "values": {
                    "id": i, "amount": {"t": "dec", "v": format!("{}.50", i * 3)}, "status": status}}],
                "shares": [{"t": "dec", "v": format!("{}.50", i * 3)}, 1],
            })
        })
        .filter(|leaf| leaf["rows"][0]["values"]["status"] == "paid")
        .collect()
}

fn body(total: &str, _count: usize) -> Json {
    json!({
        "metric": {"name": "revenue.total", "column": "x", "where": {}, "as_of": null},
        "result": {"value": {"t": "dec", "v": total}},
        "formula": {
            "expression": "SUM(amount)",
            "composed": "SUM(main.payments.amount)",
            "aggregates": [
                {"function": "SUM", "sql": "SUM(amount)", "share": "payments.amount"},
                {"function": "COUNT", "sql": "COUNT(*)", "share": "1"}
            ],
            "result": "$0",
            "predicates": ["payments.status <> 'returned'"],
        },
        "lineage": {"sources": ["main.payments.amount"], "conditions": []},
        "code": {"commit": "abc", "dirty": false},
        "created": "2024-01-01T00:00:00Z",
        "notes": [],
    })
}

fn total(leaves: &[Json]) -> String {
    let sum: i64 = leaves
        .iter()
        .map(|l| {
            let v = l["shares"][0]["v"].as_str().unwrap();
            (v.parse::<f64>().unwrap() * 100.0).round() as i64
        })
        .sum();
    format!("{}.{:02}", sum / 100, sum % 100)
}

fn make(count: i64, seed: Option<&[u8]>) -> (String, Vec<u8>, Vec<Json>) {
    let leaves = rows(count);
    let (proof, data) = commit(
        &body(&total(&leaves), 1).to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        seed,
        &BLIND,
    )
    .unwrap();
    (proof, data, leaves)
}

fn failing(report: &Json) -> Vec<String> {
    report["checks"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|c| c["status"] == "fail")
        .map(|c| {
            format!(
                "{}: {}",
                c["name"].as_str().unwrap(),
                c["message"].as_str().unwrap()
            )
        })
        .collect()
}

/// A sample of `sample` leaves and as many points of the total, opened by the holder and checked.
fn flow(proof: &str, data: &[u8], seed: &[u8], sample: u64) -> Json {
    let request = request(proof, sample, sample, seed).unwrap().to_string();
    let (openings, _) = open(&request, data).unwrap();
    opened(proof, &request, &openings, &[])
}

#[test]
fn an_honest_proof_audits_and_its_openings_check() {
    let (proof, data, leaves) = make(60, None);
    let report = audited(&proof, None);
    assert_eq!(failing(&report), Vec::<String>::new(), "{report}");
    let report = flow(&proof, &data, &[3u8; 16], 20);
    assert_eq!(failing(&report), Vec::<String>::new(), "{report}");
    assert_eq!(report["recomputed"], 40);
    assert_eq!(report["sample"], 20);
    assert_eq!(report["points"], 20);
    assert_eq!(report["leaves"], leaves.len());
}

#[test]
fn the_proof_is_deterministic_and_the_blinding_secret_changes_every_hash() {
    let (one, data_one, leaves) = make(30, None);
    let (two, data_two, _) = make(30, None);
    assert_eq!(one, two);
    assert_eq!(data_one, data_two);
    // Another secret: the same number and the same rows, but no hash in common.
    let (three, data_three) = commit(
        &body(&total(&leaves), 1).to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &[8u8; 32],
    )
    .unwrap();
    let root = |text: &str| -> Json {
        serde_json::from_str::<Json>(text).unwrap()["commitment"]["root"].clone()
    };
    assert_ne!(root(&one), root(&three));
    assert_ne!(data_one, data_three);
    assert_eq!(failing(&audited(&three, None)), Vec::<String>::new());
    // A blinding secret too short to blind is refused.
    assert!(
        commit(
            &body(&total(&leaves), 1).to_string(),
            &serde_json::to_vec(&leaves).unwrap(),
            None,
            &[1u8; 4],
        )
        .is_err()
    );
}

#[test]
fn a_result_the_rows_do_not_give_makes_no_proof() {
    let leaves = rows(10);
    let error = commit(
        &body("1.00", 1).to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap_err();
    assert!(error.0.contains("do not give the number"), "{error}");
}

#[test]
fn an_edited_result_formula_or_commitment_is_found() {
    let (proof, _, _) = make(40, None);
    let edit = |f: &dyn Fn(&mut Json)| {
        let mut json: Json = serde_json::from_str(&proof).unwrap();
        f(&mut json);
        audited(&json.to_string(), None)
    };
    let result = edit(&|j| j["result"]["value"] = json!({"t": "dec", "v": "99999.00"}));
    let failures = failing(&result).join("\n");
    assert!(
        failures.contains("aggregate: the committed rows aggregate to"),
        "{failures}"
    );
    assert!(failures.contains("id: "), "{failures}");

    // The formula's text and its digest are one: an edit of the text alone is not a Konstruct proof.
    let formula = edit(&|j| j["formula"]["composed"] = json!("SUM(main.payments.amount) * 2"));
    assert_eq!(
        failing(&formula),
        vec!["structure: the formula's digest is not the digest of its text: the proof was not made by Konstruct".to_string()]
    );

    let root = edit(&|j| j["commitment"]["root"] = json!("00".repeat(32)));
    assert!(failing(&root).iter().any(|f| f.starts_with("id: ")));

    let mass = edit(&|j| j["commitment"]["mass"] = json!("1"));
    let failures = failing(&mass).join("\n");
    assert!(failures.contains("states a sum of"), "{failures}");

    let structure = edit(&|j| {
        j["commitment"].as_object_mut().unwrap().remove("root");
    });
    assert_eq!(
        failing(&structure),
        vec!["structure: the proof has no 'commitment.root'".to_string()]
    );
}

#[test]
fn a_signature_binds_the_proof_and_the_key() {
    let seed = [5u8; 32];
    let (proof, _, _) = make(25, Some(&seed));
    let public = super::tree::hex(&super::sign::sign(&seed, b"x").unwrap().0);
    let report = audited(&proof, Some(&public));
    assert_eq!(failing(&report), Vec::<String>::new(), "{report}");
    assert_eq!(report["signed"], true);
    let other = super::tree::hex(&super::sign::sign(&[6u8; 32], b"x").unwrap().0);
    let wrong = failing(&audited(&proof, Some(&other))).join("\n");
    assert!(wrong.contains("and not by the expected key"), "{wrong}");
    assert!(!wrong.contains(&other), "the expected key is never printed");

    // Changing the proof and fixing its id still breaks the signature.
    let mut json: Json = serde_json::from_str(&proof).unwrap();
    json["metric"]["name"] = json!("revenue.other");
    json["id"] = json!(super::tree::hex(&super::audit::id_of(&json)));
    let failures = failing(&audited(&json.to_string(), None)).join("\n");
    assert!(
        failures.contains("signature: the signature does not match the proof"),
        "{failures}"
    );

    let unsigned = make(25, None).0;
    assert!(
        failing(&audited(&unsigned, Some(&public)))
            .iter()
            .any(|f| f.contains("not signed"))
    );
}

#[test]
fn a_changed_source_row_a_changed_share_and_a_wrong_row_are_each_found() {
    let (proof, data, _) = make(40, None);
    let seed = [9u8; 16];
    let request = request(&proof, 40, 0, &seed).unwrap().to_string();
    let honest: Json = serde_json::from_str(&open(&request, &data).unwrap().0).unwrap();
    let verdict =
        |openings: &Json| failing(&opened(&proof, &request, &openings.to_string(), &[])).join("\n");
    assert_eq!(verdict(&honest), "");

    // One source row's amount changed, the share left as it was.
    let mut changed = honest.clone();
    changed["openings"][3]["leaf"]["rows"][0]["values"]["amount"] =
        json!({"t": "dec", "v": "1.00"});
    let message = verdict(&changed);
    assert!(
        message.contains("leaf") && message.contains("does not lead to the committed root"),
        "{message}"
    );

    // The row and its share changed together: the path no longer leads to the root.
    let mut both = changed.clone();
    both["openings"][3]["leaf"]["shares"][0] = json!({"t": "dec", "v": "1.00"});
    assert!(verdict(&both).contains("does not lead to the committed root"));

    // A leaf that is not one of the committed leaves, with a valid-looking path.
    let mut swapped = honest.clone();
    let other = swapped["openings"][4]["leaf"].clone();
    swapped["openings"][3]["leaf"] = other;
    assert!(verdict(&swapped).contains("committed root"));

    // A leaf with its salt taken off: it is not a committed leaf.
    let mut unsalted = honest.clone();
    unsalted["openings"][3]["leaf"]
        .as_object_mut()
        .unwrap()
        .remove("salt");
    assert!(verdict(&unsalted).contains("no salt"));

    // A path with a sibling removed.
    let mut short = honest.clone();
    short["openings"][2]["path"].as_array_mut().unwrap().pop();
    assert!(verdict(&short).contains("siblings"));

    // Openings for other leaves than the ones asked for: an unanswered request is a failure.
    let mut partial = honest.clone();
    partial["openings"].as_array_mut().unwrap().truncate(5);
    assert!(verdict(&partial).contains("were asked for and not opened"));

    // A request the auditor never issued.
    let mut forged = honest.clone();
    forged["request"]["seed"] = json!("11".repeat(16));
    assert!(verdict(&forged).contains("another request"));
}

/// A proof of leaves whose shares or rows break what the proof then states of them, made by
/// stating nothing at commit time (so that nothing is checked) and adding the text afterwards,
/// as a holder who builds the proof by hand would.
fn hand_made(leaves: &[Json], states: &dyn Fn(&mut Json)) -> (String, Vec<u8>) {
    let mut plain = body(&total(leaves), 1);
    for aggregate in plain["formula"]["aggregates"].as_array_mut().unwrap() {
        aggregate.as_object_mut().unwrap().remove("share");
    }
    plain["formula"]["predicates"] = json!([]);
    let (proof, data) = commit(
        &plain.to_string(),
        &serde_json::to_vec(leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let mut json: Json = serde_json::from_str(&proof).unwrap();
    states(&mut json);
    json["id"] = json!(super::tree::hex(&super::audit::id_of(&json)));
    (json.to_string(), data)
}

#[test]
fn a_leaf_whose_share_the_formula_does_not_give_makes_no_proof() {
    let mut leaves = rows(20);
    leaves[7]["shares"][0] = json!({"t": "dec", "v": "1000.00"});
    let error = commit(
        &body(&total(&leaves), 1).to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap_err();
    assert!(
        error.0.contains("1 of 16 leaves do not bear out") && error.0.contains("share 0 is 1000"),
        "{error}"
    );
}

#[test]
fn a_hand_made_leaf_whose_share_the_formula_does_not_give_is_found_by_recomputing() {
    let mut leaves = rows(20);
    leaves[7]["shares"][0] = json!({"t": "dec", "v": "1000.00"});
    let (proof, data) = hand_made(&leaves, &|j| {
        j["formula"]["aggregates"][0]["share"] = json!("payments.amount");
        j["formula"]["aggregates"][1]["share"] = json!("1");
    });
    let report = flow(&proof, &data, &[1u8; 16], 20);
    let failures = failing(&report).join("\n");
    assert!(
        failures.contains("share 0 is 1000 but payments.amount gives"),
        "{failures}"
    );
}

#[test]
fn a_row_that_breaks_a_filter_makes_no_proof_and_is_found_when_hand_made() {
    let mut leaves = rows(20);
    leaves[3]["rows"][0]["values"]["status"] = json!("returned");
    let error = commit(
        &body(&total(&leaves), 1).to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap_err();
    assert!(error.0.contains("does not belong"), "{error}");
    let (proof, data) = hand_made(&leaves, &|j| {
        j["formula"]["predicates"] = json!(["payments.status <> 'returned'"]);
    });
    let failures = failing(&flow(&proof, &data, &[2u8; 16], 20)).join("\n");
    assert!(failures.contains("does not belong"), "{failures}");
}

#[test]
fn what_cannot_be_evaluated_fails_the_audit_unless_it_is_accepted() {
    let leaves = rows(12);
    let mut body = body(&total(&leaves), 1);
    body["formula"]["aggregates"][0]["share"] = json!("payments.amount LIKE 'x%'");
    body["formula"]["aggregates"][1]
        .as_object_mut()
        .unwrap()
        .remove("share");
    body["formula"]["predicates"] = json!(["payments.status ILIKE 'p%'"]);
    let (proof, _) = commit(
        &body.to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let derived = json!({
        "aggregates": [
            {"function": "SUM", "share": "payments.amount LIKE 'x%'"},
            {"function": "COUNT", "share": null}
        ],
        "result": "$0",
        "predicates": ["payments.status ILIKE 'p%'"],
    });
    let strict = audit(
        &proof,
        &Options {
            derived: Some(&derived),
            ..Options::default()
        },
    );
    let failures = failing(&strict).join("\n");
    assert!(
        failures.contains("recompute: 3 thing(s) cannot be checked against an opened row")
            && failures.contains("--accept filter,share")
            && failures.contains("states no share")
            && failures.contains("the filter payments.status ILIKE"),
        "{failures}"
    );
    let accepted = audit(
        &proof,
        &Options {
            derived: Some(&derived),
            accept: &["share".to_string(), "filter".to_string()],
            ..Options::default()
        },
    );
    assert_eq!(failing(&accepted), Vec::<String>::new(), "{accepted}");
    assert_eq!(accepted["accepted_unchecked"].as_array().unwrap().len(), 3);
    let skipped = accepted["checks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|c| c["name"] == "recompute")
        .unwrap();
    assert_eq!(skipped["status"], "skip");
    assert!(
        skipped["message"]
            .as_str()
            .unwrap()
            .contains("accepted without checking")
    );
    // The openings say the same.
    let request = request(&proof, 5, 5, &[1u8; 16]).unwrap().to_string();
    let (openings, _) = open(
        &request,
        &commit(
            &body.to_string(),
            &serde_json::to_vec(&leaves).unwrap(),
            None,
            &BLIND,
        )
        .unwrap()
        .1,
    )
    .unwrap();
    assert!(
        failing(&opened(&proof, &request, &openings, &[]))
            .iter()
            .any(|f| f.contains("--accept filter,share"))
    );
    assert_eq!(
        failing(&opened(
            &proof,
            &request,
            &openings,
            &["filter".to_string(), "share".to_string()]
        )),
        Vec::<String>::new()
    );
}

#[test]
fn what_the_proof_evaluates_must_be_what_its_composed_formula_gives() {
    let (proof, _, _) = make(20, None);
    let edit = |f: &dyn Fn(&mut Json)| {
        let mut json: Json = serde_json::from_str(&proof).unwrap();
        f(&mut json);
        json["id"] = json!(super::tree::hex(&super::audit::id_of(&json)));
        failing(&audited(&json.to_string(), None)).join("\n")
    };
    let doubled = edit(&|j| j["formula"]["result"] = json!("$0 * 2"));
    assert!(
        doubled.contains("derivation: the result is $0 * 2 but the composed formula gives $0"),
        "{doubled}"
    );
    let share = edit(&|j| j["formula"]["aggregates"][0]["share"] = json!("1"));
    assert!(
        share.contains(
            "the share of aggregate 0 is 1 but the composed formula gives payments.amount"
        ),
        "{share}"
    );
    let no_filter = edit(&|j| j["formula"]["predicates"] = json!([]));
    assert!(
        no_filter.contains("the filter payments.status <> 'returned' is left out of the proof"),
        "{no_filter}"
    );
    let extra =
        edit(&|j| j["formula"]["predicates"] = json!(["payments.status <> 'returned'", "1 = 1"]));
    assert!(
        extra.contains("the filter 1 = 1 is not one the conditions give"),
        "{extra}"
    );
    let (problems, _) = super::audit::compare_derived(
        &json!({"aggregates": [{"function": "MAX", "share": "x"}], "result": "$0", "predicates": []}),
        &json!({"aggregates": [{"function": "SUM", "share": "x"}], "result": "$0", "predicates": []}),
    );
    assert_eq!(
        problems,
        vec!["aggregate 0 is MAX but the composed formula has SUM".to_string()]
    );
    // No derivation at all is not a pass.
    let bare = audit(&proof, &Options::default());
    assert!(
        failing(&bare)
            .iter()
            .any(|f| f.starts_with("derivation: ") && f.contains("could not be derived"))
    );
}

#[test]
fn the_data_file_must_be_the_committed_one() {
    let (proof, data, _) = make(20, None);
    let request = request(&proof, 5, 5, &[1u8; 16]).unwrap().to_string();
    let mut tampered = data.clone();
    let at = tampered.iter().rposition(|b| *b == b'5').unwrap();
    tampered[at] = b'6';
    let error = open(&request, &tampered).unwrap_err();
    assert!(
        error.0.contains("does not hold the committed rows"),
        "{error}"
    );
}

#[test]
fn min_max_and_ratio_aggregates_commit_and_check() {
    let leaves: Vec<Json> = (1..=9i64)
        .map(|i| json!({"rows": [{"relation": "t", "values": {"x": i}}], "shares": [i, i, i, 1]}))
        .collect();
    let body = json!({
        "metric": {"name": "m"},
        "result": {"value": {"t": "dec", "v": "5"}},
        "formula": {
            "composed": "AVG(t.x)",
            "digest": "",
            "aggregates": [
                {"function": "MIN", "sql": "MIN(x)", "share": "t.x"},
                {"function": "MAX", "sql": "MAX(x)", "share": "t.x"},
                {"function": "AVG", "sql": "AVG(x)", "share": "t.x"},
                {"function": "COUNT", "sql": "COUNT(*)", "share": "1"}
            ],
            "result": "$2 + ($1 - $0) / $3 * 0",
            "predicates": [],
        },
        "lineage": {"conditions": []},
        "code": {"commit": "c"},
    });
    let (proof, data) = commit(
        &body.to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let derived = json!({
        "aggregates": [
            {"function": "MIN", "share": "t.x"}, {"function": "MAX", "share": "t.x"},
            {"function": "AVG", "share": "t.x"}, {"function": "COUNT", "share": "1"}],
        "result": "$2 + ($1 - $0) / $3 * 0",
        "predicates": [],
    });
    let report = audit(
        &proof,
        &Options {
            derived: Some(&derived),
            ..Options::default()
        },
    );
    assert_eq!(failing(&report), Vec::<String>::new(), "{report}");
    assert_eq!(
        failing(&flow(&proof, &data, &[4u8; 16], 9)),
        Vec::<String>::new()
    );
}

fn leaf(n: i64, tag: &str) -> Leaf {
    Leaf {
        rows: vec![SourceRow {
            relation: "t".into(),
            values: [
                ("x".to_string(), Value::int(i128::from(n))),
                ("tag".to_string(), Value::Text(tag.into())),
            ]
            .into_iter()
            .collect(),
        }],
        shares: vec![Value::int(i128::from(n))],
        salt: vec![n as u8; 32],
    }
}

fn node(leaf: &Leaf) -> Node {
    Node::of_leaf(&[Kind::Sum], leaf).unwrap()
}

proptest! {
    /// Merkle soundness: every honest leaf climbs to the root, and no changed leaf, share,
    /// index, sibling or tree size does.
    #[test]
    fn a_path_leads_to_the_root_only_for_the_committed_leaf(
        values in proptest::collection::vec(-1000i64..1000, 1..40),
        pick in 0usize..40,
        other in -2000i64..2000,
        flip in 0usize..64,
    ) {
        let leaves: Vec<Leaf> = values.iter().enumerate().map(|(i, v)| leaf(*v, &i.to_string())).collect();
        let tree = Tree::new(leaves.iter().map(node).collect()).unwrap();
        let n = leaves.len() as u64;
        let at = pick % leaves.len();
        let path = tree.path(at);
        let climbed = climb(node(&leaves[at]), at as u64, n, &path).unwrap();
        prop_assert_eq!(climbed.sealed, tree.sealed());
        prop_assert_eq!(climbed.root.partials, tree.root().partials.clone());
        prop_assert_eq!(climbed.root.mass, tree.root().mass);

        // A different row, or the same row with a different share.
        let mut moved = leaves[at].clone();
        moved.shares[0] = Value::int(i128::from(other));
        if moved != leaves[at] {
            let climbed = climb(node(&moved), at as u64, n, &path).unwrap();
            prop_assert_ne!(climbed.sealed, tree.sealed());
        }
        let mut relabelled = leaves[at].clone();
        relabelled.rows[0].values.insert("tag".into(), Value::Text("forged".into()));
        let climbed = climb(node(&relabelled), at as u64, n, &path).unwrap();
        prop_assert_ne!(climbed.sealed, tree.sealed());

        // A flipped bit in a sibling's hash.
        if !path.is_empty() {
            let mut bent = path.clone();
            let i = flip % bent.len();
            bent[i].hash[flip % 32] ^= 1 << (flip % 8);
            let climbed = climb(node(&leaves[at]), at as u64, n, &bent).unwrap();
            prop_assert_ne!(climbed.sealed, tree.sealed());
            // A sibling's partials or mass changed: the parent's hash covers both.
            let mut inflated = path.clone();
            inflated[i].partials = vec![super::tree::Partial::Sum(Some(super::value::Acc {
                value: super::value::Dec::int(123_456), inexact: false }))];
            inflated[i].mass = 200_000_000_000;
            if let Ok(climbed) = climb(node(&leaves[at]), at as u64, n, &inflated) {
                prop_assert_ne!(climbed.sealed, tree.sealed());
            }
            let mut heavier = path.clone();
            heavier[i].mass += 1;
            if let Ok(climbed) = climb(node(&leaves[at]), at as u64, n, &heavier) {
                prop_assert_ne!(climbed.sealed, tree.sealed());
            }
        }
        // The same path claimed at another index or in a tree of another size.
        let shifted = (at as u64 + 1) % n;
        if shifted != at as u64 && let Ok(climbed) = climb(node(&leaves[at]), shifted, n, &path) {
            prop_assert_ne!(climbed.sealed, tree.sealed());
        }
        if let Ok(climbed) = climb(node(&leaves[at]), at as u64, n + 1, &path) {
            prop_assert_ne!(climbed.sealed, tree.sealed());
        }
    }
}

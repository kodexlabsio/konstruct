//! Regression tests of the attacks on what a sample can and cannot show, each a way to state a
//! number that its rows do not give and to pass the checks that were made. Each passed an earlier
//! version, or is a limit the audit now says out loud.

use serde_json::{Value as Json, json};

use super::audit::{Options, audit, request, requested};
use super::commit::commit;
use super::flow::{BLIND, audited, derived, opened};
use super::tree::{Kind, Node, Partial, Sibling, climb, hex, leaf_hash, seal};
use super::value::{Acc, Dec, Leaf, Value};

fn row(id: i64, amount: &str) -> Json {
    json!({"rows": [{"relation": "main.payments", "values": {
        "id": id, "amount": {"t": "dec", "v": amount}, "status": "paid"}}],
        "shares": [{"t": "dec", "v": amount}, 1]})
}

fn body(total: &str, result: &str) -> Json {
    json!({
        "metric": {"name": "revenue.total", "column": "x", "where": {}, "as_of": null},
        "result": {"value": {"t": "dec", "v": total}},
        "formula": {"expression": "e", "composed": "SUM(main.payments.amount)",
            "aggregates": [{"function": "SUM", "sql": "SUM(amount)", "share": "payments.amount"},
                           {"function": "COUNT", "sql": "COUNT(*)", "share": "1"}],
            "result": result, "predicates": ["payments.status <> 'returned'"]},
        "lineage": {"sources": [], "conditions": []},
        "code": {"commit": "abc", "dirty": false}, "created": "2024-01-01T00:00:00Z", "notes": [],
    })
}

const KINDS: [Kind; 2] = [Kind::Sum, Kind::Count];

/// A tree built by hand over `rows`, with `lie` applied to the node at (level, index) after it
/// was computed, and the parents above it computed without the check that refuses a lie.
struct Forger {
    levels: Vec<Vec<Node>>,
    leaves: Vec<Json>,
}

impl Forger {
    fn new(rows: &[Json], at: (usize, usize), lie: &dyn Fn(&mut Node)) -> Forger {
        let mut sorted: Vec<Leaf> = rows
            .iter()
            .enumerate()
            .map(|(i, l)| {
                let mut leaf = Leaf::from_json(l).unwrap();
                leaf.salt = vec![(i % 250) as u8 + 1; 32];
                leaf
            })
            .collect();
        sorted.sort_by_key(leaf_hash);
        let mut levels = vec![
            sorted
                .iter()
                .map(|l| Node::of_leaf(&KINDS, l).unwrap())
                .collect::<Vec<_>>(),
        ];
        if at.0 == 0 {
            lie(&mut levels[0][at.1]);
        }
        while levels.last().unwrap().len() > 1 {
            let below = levels.last().unwrap();
            let mut level: Vec<Node> = below
                .chunks(2)
                .map(|p| {
                    if p.len() == 2 {
                        Node::join_unchecked(&p[0], &p[1]).unwrap()
                    } else {
                        p[0].clone()
                    }
                })
                .collect();
            if levels.len() == at.0 {
                lie(&mut level[at.1]);
            }
            levels.push(level);
        }
        Forger {
            levels,
            leaves: sorted.iter().map(Leaf::to_json).collect(),
        }
    }

    fn root(&self) -> &Node {
        &self.levels.last().unwrap()[0]
    }

    /// The leaf that covers `point` by the masses this tree states.
    fn find(&self, point: u128) -> usize {
        let (mut left_over, mut at) = (point, 0usize);
        for level in self.levels[..self.levels.len() - 1].iter().rev() {
            let left = 2 * at;
            at = match level.get(left + 1) {
                Some(_) if left_over >= level[left].mass => {
                    left_over -= level[left].mass;
                    left + 1
                }
                _ => left,
            };
        }
        at
    }

    fn index_of(&self, amount: &str) -> usize {
        let wanted = Value::from_json(&json!({"t": "dec", "v": amount})).unwrap();
        self.leaves
            .iter()
            .position(|l| Leaf::from_json(l).unwrap().shares[0] == wanted)
            .unwrap()
    }

    /// The proof that states what this tree's root gives, with its id made over it.
    fn proof(&self, rows: &[Json], honest_total: &str, result: &str, value: Json) -> String {
        let mut proof: Json = serde_json::from_str(
            &commit(
                &body(honest_total, result).to_string(),
                &serde_json::to_vec(rows).unwrap(),
                None,
                &BLIND,
            )
            .unwrap()
            .0,
        )
        .unwrap();
        let root = self.root();
        proof["commitment"]["root"] = json!(hex(&seal(root, self.levels[0].len() as u64)));
        proof["commitment"]["mass"] = json!(root.mass.to_string());
        proof["commitment"]["aggregate"] = json!(
            root.partials
                .iter()
                .map(Partial::to_json)
                .collect::<Vec<_>>()
        );
        proof["result"]["text"] = json!(Value::from_json(&value).unwrap().show());
        proof["result"]["value"] = value;
        proof["id"] = json!(hex(&super::audit::id_of(&proof)));
        proof.to_string()
    }

    /// The openings the cheat gives: the leaves asked for and, for each point, the leaf that
    /// covers it in the cheat's own tree.
    fn openings(&self, request: &Json) -> String {
        let wanted = requested(request).unwrap();
        let entry = |index: usize, slot: Option<usize>| {
            let mut at = index;
            let mut path = Vec::new();
            for level in &self.levels[..self.levels.len() - 1] {
                if let Some(s) = level.get(at ^ 1) {
                    path.push(json!({"hash": hex(&s.hash),
                        "partials": s.partials.iter().map(Partial::to_json).collect::<Vec<_>>(),
                        "mass": s.mass.to_string()}));
                }
                at /= 2;
            }
            let mut value = json!({"index": index, "leaf": self.leaves[index], "path": path});
            if let Some(slot) = slot {
                value["slot"] = json!(slot);
            }
            value
        };
        let openings: Vec<Json> = wanted
            .leaves
            .iter()
            .map(|i| entry(*i as usize, None))
            .collect();
        let units: Vec<Json> = wanted
            .points
            .iter()
            .enumerate()
            .map(|(slot, point)| entry(self.find(*point), Some(slot)))
            .collect();
        json!({"format": "konstruct-proof-openings", "format_version": 1, "request": request,
               "openings": openings, "units": units})
        .to_string()
    }

    /// How many of `seeds` requests of `leaves` leaves and `points` points the cheat's openings
    /// fail, and the last verdict.
    fn caught(&self, proof: &str, leaves: u64, points: u64, seeds: u8) -> (u32, Json) {
        let mut caught = 0;
        let mut last = Json::Null;
        for seed in 0..seeds {
            let req = request(proof, leaves, points, &[seed; 32]).unwrap();
            let verdict = opened(proof, &req.to_string(), &self.openings(&req), &[]);
            if verdict["ok"] == false {
                caught += 1;
            }
            last = verdict;
        }
        (caught, last)
    }
}

fn audit_ok(proof: &str) -> bool {
    let report = audited(proof, None);
    if report["ok"] != true {
        eprintln!("AUDIT {report}");
    }
    report["ok"] == true
}

#[test]
fn a_refund_hidden_by_stating_it_as_zero_is_found_only_by_draws_of_leaves() {
    // A refund of -1,000,000 stated as a sum of 0 and a mass of 0 proves 144 for a truth of
    // -999,856. Nothing about it can be seen from the root, and no point of the total lands on a
    // leaf that weighs nothing: draws by amount are no protection against an error towards zero.
    let mut rows: Vec<Json> = (1..=16).map(|i| row(i, &format!("{i}.50"))).collect();
    rows.push(row(99, "-1000000.00"));
    let at = Forger::new(&rows, (0, 0), &|_| {}).index_of("-1000000.00");
    let forger = Forger::new(&rows, (0, at), &|n: &mut Node| {
        n.partials[0] = Partial::Sum(Some(Acc {
            value: Dec::ZERO,
            inexact: false,
        }));
        n.mass = 0;
    });
    let proof = forger.proof(&rows, "-999856.00", "$0", json!({"t": "dec", "v": "144"}));
    assert!(audit_ok(&proof));
    // 100 points by amount: never reach it.
    let (by_amount, _) = forger.caught(&proof, 0, 100, 40);
    assert_eq!(by_amount, 0, "the limit the guide states");
    // Leaves find it as often as the leaves bound says, and every leaf finds it surely.
    let (by_three_leaves, _) = forger.caught(&proof, 3, 0, 40);
    assert!(
        (1..40).contains(&by_three_leaves),
        "3 of 17 leaves found it in {by_three_leaves} of 40 samples"
    );
    let (by_every_leaf, verdict) = forger.caught(&proof, 17, 0, 10);
    assert_eq!(by_every_leaf, 10, "{verdict}");
    // The audit does not claim more: a result that is not much smaller than the mass shows no
    // warning, and the bounds it prints are the two it is given.
    let req = request(&proof, 3, 100, &[1u8; 32]).unwrap();
    let verdict = opened(&proof, &req.to_string(), &forger.openings(&req), &[]);
    assert_eq!(verdict["soundness"]["points"], 100);
    assert!(verdict["soundness"]["mass_ratio"].as_f64().unwrap() < 10.0);
}

#[test]
fn rows_that_cancel_dilute_the_draws_by_amount_and_the_audit_says_so() {
    // Two rows of +1e9 and -1e9 add 2e9 to the mass and nothing to the result. A node that
    // overstates the result 6,945 times states 0.05% of the mass, which 100 points rarely reach.
    let mut rows: Vec<Json> = (1..=16).map(|i| row(i, &format!("{i}.50"))).collect();
    rows.push(row(97, "1000000000.00"));
    rows.push(row(98, "-1000000000.00"));
    let forger = Forger::new(&rows, (1, 0), &|n: &mut Node| {
        if let Partial::Sum(Some(acc)) = &mut n.partials[0] {
            acc.value = acc.value.plus(Dec::int(1_000_000)).unwrap();
        }
        n.mass += 1_000_000_000_000;
    });
    let proof = forger.proof(&rows, "144.00", "$0", json!({"t": "dec", "v": "1000144"}));
    assert!(audit_ok(&proof));
    let (by_amount, _) = forger.caught(&proof, 0, 100, 40);
    assert!(
        by_amount < 40,
        "{by_amount}: points were meant to be diluted"
    );
    // What the audit says of it: the mass is about 2,000 times the result, and the bound of the
    // draws by amount is of the share of the mass a node states.
    let req = request(&proof, 0, 100, &[3u8; 32]).unwrap();
    let verdict = opened(&proof, &req.to_string(), &forger.openings(&req), &[]);
    let sound = &verdict["soundness"];
    let ratio = sound["mass_ratio"].as_f64().unwrap();
    assert!(ratio > 1500.0, "{sound}");
    assert_eq!(sound["mass_is_large"], true);
    let bound = sound["units"]
        .as_array()
        .unwrap()
        .iter()
        .find(|u| u["fraction"] == 0.01)
        .unwrap()["bound"]
        .as_f64()
        .unwrap();
    assert!((bound - 0.99f64.powi(100)).abs() < 1e-12, "{bound}");
    // Every leaf opened finds the node.
    let (by_every_leaf, verdict) = forger.caught(&proof, 18, 0, 5);
    assert_eq!(by_every_leaf, 5, "{verdict}");
    // And the honest tree over the same rows has the same large ratio, so it is a property of
    // the rows and not of the lie.
    let honest = Forger::new(&rows, (9, 0), &|_| {});
    assert!(honest.root().mass as f64 / 1e6 / 144.0 > 10.0);
}

#[test]
fn a_node_cannot_state_a_count_larger_than_the_leaves_beneath_it() {
    // A leaf's parent stating a count of 1,000,000 proved an average of 9.0 as 0.000144.
    let rows: Vec<Json> = (1..=16).map(|i| row(i, &format!("{i}.50"))).collect();
    let at = Forger::new(&rows, (0, 0), &|_| {}).index_of("1.50");
    let forger = Forger::new(&rows, (0, at), &|n: &mut Node| {
        n.partials[1] = Partial::Count(1_000_000);
    });
    let proof = forger.proof(
        &rows,
        "9",
        "$0 / $1",
        json!({"t": "dec", "v": "0.000143997840032399513"}),
    );
    // Not even the root of that proof can be stated: it counts more than it has leaves.
    let mut ratio = derived();
    ratio["result"] = json!("$0 / $1");
    let report = audit(
        &proof,
        &Options {
            expected_key: None,
            accept: &[],
            derived: Some(&ratio),
        },
    );
    let failures: Vec<String> = report["checks"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|c| c["status"] == "fail")
        .map(|c| c["message"].as_str().unwrap().to_string())
        .collect();
    assert!(
        failures
            .iter()
            .any(|m| m.contains("states a count of") && m.contains("16 leaves")),
        "{failures:?}"
    );
    // A sibling on a path that states more than the leaves under it are is refused, at any level.
    let honest = Forger::new(&rows, (9, 0), &|_| {});
    let node = Node::of_leaf(&KINDS, &Leaf::from_json(&honest.leaves[0]).unwrap()).unwrap();
    for (level, spare) in [(0usize, 1u64), (1, 2), (2, 4)] {
        let mut path: Vec<Sibling> = Vec::new();
        let mut at = 0usize;
        for l in &honest.levels[..honest.levels.len() - 1] {
            let s = &l[at ^ 1];
            path.push(Sibling {
                hash: s.hash,
                partials: s.partials.clone(),
                mass: s.mass,
            });
            at /= 2;
        }
        path[level].partials[1] = Partial::Count(spare + 1);
        let error = climb(node.clone(), 0, 16, &path).unwrap_err();
        assert!(error.0.contains("states a count of"), "{level}: {error}");
        // Up to the leaves beneath is allowed (and then found by the hash).
        path[level].partials[1] = Partial::Count(spare);
        assert!(climb(node.clone(), 0, 16, &path).is_ok(), "{level}");
    }
}

#[test]
fn the_count_of_an_average_is_bounded_by_its_leaves_too() {
    let leaf = |n: i128| Leaf {
        rows: vec![],
        shares: vec![Value::int(n)],
        salt: vec![n as u8; 32],
    };
    let kinds = [Kind::Avg];
    let a = Node::of_leaf(&kinds, &leaf(1)).unwrap();
    let mut b = Node::of_leaf(&kinds, &leaf(2)).unwrap();
    b.partials[0] = Partial::Avg(
        Some(Acc {
            value: Dec::int(2),
            inexact: false,
        }),
        50,
    );
    assert!(Node::join(&a, &b).unwrap_err().0.contains("count of"));
}

#[test]
fn a_minimum_or_maximum_has_no_bound_and_is_found_only_beneath_the_node_that_states_it() {
    // Documented, not fixed: a node can state any extreme. Opening a leaf beneath it shows the
    // climb computes another, but nothing about the root does.
    let tree = |value: i128| {
        let leaf = |n: i128| Leaf {
            rows: vec![],
            shares: vec![Value::int(n)],
            salt: vec![n as u8; 32],
        };
        let kinds = [Kind::Min];
        let a = Node::of_leaf(&kinds, &leaf(5)).unwrap();
        let b = Node::of_leaf(&kinds, &leaf(7)).unwrap();
        let mut liar = Node::join_unchecked(&a, &b).unwrap();
        liar.partials[0] = Partial::Min(Some(Value::int(value)));
        liar
    };
    let honest = tree(5);
    let lying = tree(-1_000_000);
    assert!(super::tree::check_claim(&lying.partials, lying.mass, lying.leaves).is_ok());
    assert_eq!(
        honest.hash, lying.hash,
        "the node's own hash does not cover its partials"
    );
}

fn flat_with_nested_result(result: &str) -> (String, Json) {
    // An aggregate of aggregates, MAX(SUM(...)): the outer expression is derived, never accepted.
    let leaves: Vec<Json> = (1..=6i64)
        .map(|i| json!({"rows": [{"relation": "t", "values": {"day": i}}], "shares": [i * 100]}))
        .collect();
    let body = json!({
        "metric": {"name": "best_day"}, "result": {"value": {"t": "dec", "v": "600"}},
        "formula": {"composed": "MAX(SUM(t.amount))", "digest": "",
            "aggregates": [{"function": "MAX", "sql": "MAX(daily)"}],
            "result": result, "predicates": []},
        "lineage": {"conditions": []}, "code": {"commit": "c"},
    });
    let mut body = body;
    if result != "$0" {
        body["result"]["value"] = json!({"t": "dec", "v": "1200"});
    }
    let (proof, _) = commit(
        &body.to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let derived = json!({
        "aggregates": [{"function": "MAX", "share": null, "nested": true}],
        "result": "$0", "predicates": [], "unchecked": []});
    (proof, derived)
}

#[test]
fn an_aggregate_of_aggregates_has_its_result_formula_derived_and_never_accepted() {
    let accept = ["*".to_string()];
    let (proof, derived) = flat_with_nested_result("$0");
    let report = audit(
        &proof,
        &Options {
            expected_key: None,
            accept: &accept,
            derived: Some(&derived),
        },
    );
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(report["accepted_unchecked"].as_array().unwrap().len(), 1);
    assert!(
        report["accepted_unchecked"][0]
            .as_str()
            .unwrap()
            .starts_with("[nested]")
    );
    // Without accepting it, the audit fails and names the category to accept.
    let strict = audit(
        &proof,
        &Options {
            expected_key: None,
            accept: &[],
            derived: Some(&derived),
        },
    );
    assert_eq!(strict["ok"], false);
    assert!(strict.to_string().contains("--accept nested"), "{strict}");
    // `$0 * 2` over the same composed formula fails, whatever is accepted.
    let (doubled, derived) = flat_with_nested_result("$0 * 2");
    let report = audit(
        &doubled,
        &Options {
            expected_key: None,
            accept: &accept,
            derived: Some(&derived),
        },
    );
    assert_eq!(report["ok"], false);
    assert!(
        report
            .to_string()
            .contains("the result is $0 * 2 but the composed formula gives $0"),
        "{report}"
    );
    // A result formula that cannot be derived is a failure, not an item to accept.
    let mut underivable = derived.clone();
    underivable["result"] = Json::Null;
    let report = audit(
        &doubled,
        &Options {
            expected_key: None,
            accept: &accept,
            derived: Some(&underivable),
        },
    );
    assert!(
        report.to_string().contains("never accepted unchecked"),
        "{report}"
    );
    assert_eq!(report["ok"], false);
}

#[test]
fn a_proof_without_what_the_derivation_reads_fails_its_structure() {
    let rows: Vec<Json> = (1..=4).map(|i| row(i, &format!("{i}.50"))).collect();
    let (proof, _) = commit(
        &body("12.00", "$0").to_string(),
        &serde_json::to_vec(&rows).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    assert!(audit_ok(&proof));
    for (field, path) in [("lineage", "conditions"), ("formula", "predicates")] {
        let mut stripped: Json = serde_json::from_str(&proof).unwrap();
        stripped[field].as_object_mut().unwrap().remove(path);
        stripped["id"] = json!(hex(&super::audit::id_of(&stripped)));
        let report = audited(&stripped.to_string(), None);
        assert_eq!(report["ok"], false);
        assert_eq!(
            report["checks"][0]["message"],
            format!("the proof has no '{field}.{path}'"),
            "{report}"
        );
        let mut wrong: Json = serde_json::from_str(&proof).unwrap();
        wrong[field][path] = json!("none");
        wrong["id"] = json!(hex(&super::audit::id_of(&wrong)));
        assert!(
            audited(&wrong.to_string(), None)["checks"][0]["message"]
                .as_str()
                .unwrap()
                .contains("is not a list")
        );
    }
    // And a derivation that is not supplied is a failure, not a skip.
    let report = audit(&proof, &Options::default());
    assert_eq!(report["ok"], false);
    assert!(
        report
            .to_string()
            .contains("nothing holds the proof's own to them")
    );
}

#[test]
fn unchecked_things_are_accepted_by_category_and_the_result_formula_by_none() {
    let rows: Vec<Json> = (1..=4).map(|i| row(i, &format!("{i}.50"))).collect();
    let (proof, _) = commit(
        &body("12.00", "$0").to_string(),
        &serde_json::to_vec(&rows).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let mut with_conditions = derived();
    with_conditions["unchecked"] = json!([
        {"category": "having", "text": "the condition HAVING: SUM(x) > 1 is not decided by a row alone"},
        {"category": "window", "text": "the condition QUALIFY: ROW_NUMBER() = 1 is not decided by a row alone"}
    ]);
    let run = |accept: &[String]| {
        audit(
            &proof,
            &Options {
                expected_key: None,
                accept,
                derived: Some(&with_conditions),
            },
        )
    };
    let none = run(&[]);
    assert_eq!(none["ok"], false);
    assert!(
        none.to_string().contains("--accept having,window"),
        "{none}"
    );
    // One of the two is not enough, and what is left is named.
    let having = run(&["having".to_string()]);
    assert_eq!(having["ok"], false);
    assert!(having.to_string().contains("--accept window"), "{having}");
    assert!(!having.to_string().contains("--accept having"));
    // A category that is not there, or the wrong one, accepts nothing.
    assert_eq!(run(&["share".to_string()])["ok"], false);
    let both = run(&["having".to_string(), "window".to_string()]);
    assert_eq!(both["ok"], true, "{both}");
    assert_eq!(both["accepted_unchecked"].as_array().unwrap().len(), 2);
    assert_eq!(both["unchecked"].as_array().unwrap().len(), 2);
}

#[test]
fn a_name_that_mixes_scripts_or_is_not_normalised_fails_the_derivation() {
    let rows: Vec<Json> = (1..=4).map(|i| row(i, &format!("{i}.50"))).collect();
    let (proof, _) = commit(
        &body("12.00", "$0").to_string(),
        &serde_json::to_vec(&rows).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let mut suspicious = derived();
    suspicious["suspicious"] = json!(["payments.\u{430}mount"]);
    let report = audit(
        &proof,
        &Options {
            expected_key: None,
            accept: &["*".to_string()],
            derived: Some(&suspicious),
        },
    );
    assert_eq!(report["ok"], false);
    assert!(
        report.to_string().contains("can be mistaken for another"),
        "{report}"
    );
}

//! Regression tests of attacks on the protocol, each a way a dishonest holder, a hostile file
//! or a careless auditor could have made a proof say what is not so. Each of these passed an
//! earlier version of the protocol.

use serde_json::{Value as Json, json};

use super::audit::{Options, audit, request, requested};
use super::commit::{commit, open};
use super::flow::{BLIND, audited, derived, opened};
use super::tree::{Kind, Node, Partial, Sibling, climb, hex};
use super::value::{Acc, Dec, Leaf};

fn rows(count: i64) -> Vec<Json> {
    (1..=count)
        .map(|i| {
            json!({
                "rows": [{"relation": "main.payments", "values": {
                    "id": i, "amount": {"t": "dec", "v": format!("{i}.50")}, "status": "paid"}}],
                "shares": [{"t": "dec", "v": format!("{i}.50")}, 1],
            })
        })
        .collect()
}

fn body(total: &str) -> Json {
    json!({
        "metric": {"name": "revenue.total", "column": "x", "where": {}, "as_of": null},
        "result": {"value": {"t": "dec", "v": total}},
        "formula": {
            "expression": "SUM(amount)", "composed": "SUM(main.payments.amount)",
            "aggregates": [
                {"function": "SUM", "sql": "SUM(amount)", "share": "payments.amount"},
                {"function": "COUNT", "sql": "COUNT(*)", "share": "1"}],
            "result": "$0",
            "predicates": ["payments.status <> 'returned'"],
        },
        "lineage": {"sources": ["main.payments.amount"], "conditions": []},
        "code": {"commit": "abc", "dirty": false},
        "created": "2024-01-01T00:00:00Z", "notes": [],
    })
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

const KINDS: [Kind; 2] = [Kind::Sum, Kind::Count];
/// The 16 leaves' honest total: 1.50 + 2.50 + ... + 16.50.
const HONEST: &str = "144.00";

/// A tree by hand, so that a node can state more than its children give: every leaf honest,
/// and the parent of leaves 0 and 1 states `lie` (in millionths) more.
struct Forged {
    levels: Vec<Vec<Node>>,
    leaves: Vec<Json>,
}

impl Forged {
    fn new(lie: i64) -> Forged {
        let leaves = rows(16);
        let mut sorted: Vec<Leaf> = leaves
            .iter()
            .enumerate()
            .map(|(i, l)| {
                let mut leaf = Leaf::from_json(l).unwrap();
                leaf.salt = vec![i as u8 + 1; 32];
                leaf
            })
            .collect();
        sorted.sort_by_key(super::tree::leaf_hash);
        let mut levels = vec![
            sorted
                .iter()
                .map(|l| Node::of_leaf(&KINDS, l).unwrap())
                .collect::<Vec<_>>(),
        ];
        while levels.last().unwrap().len() > 1 {
            let below = levels.last().unwrap();
            let mut level = Vec::new();
            for (j, pair) in below.chunks(2).enumerate() {
                let mut node = Node::join(&pair[0], &pair[1]).unwrap();
                if levels.len() == 1 && j == 0 {
                    if let Partial::Sum(Some(acc)) = &mut node.partials[0] {
                        acc.value = acc
                            .value
                            .plus(Dec::int(i128::from(lie) / 1_000_000))
                            .unwrap();
                    }
                    node.mass += lie as u128;
                }
                level.push(node);
            }
            levels.push(level);
        }
        Forged {
            levels,
            leaves: sorted.iter().map(Leaf::to_json).collect(),
        }
    }

    fn root(&self) -> &Node {
        &self.levels.last().unwrap()[0]
    }

    fn path(&self, index: usize) -> Vec<Sibling> {
        let mut at = index;
        let mut path = Vec::new();
        for level in &self.levels[..self.levels.len() - 1] {
            if let Some(s) = level.get(at ^ 1) {
                path.push(Sibling {
                    hash: s.hash,
                    partials: s.partials.clone(),
                    mass: s.mass,
                });
            }
            at /= 2;
        }
        path
    }

    /// What the cheat would do: find the leaf by the masses the forged tree states.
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

    /// The proof that states the forged total, with its id made over it.
    fn proof(&self) -> String {
        let root = self.root();
        let (value, _) = root.partials[0].result().unwrap();
        let mut proof: Json = serde_json::from_str(
            &commit(
                &body(HONEST).to_string(),
                &serde_json::to_vec(&rows(16)).unwrap(),
                None,
                &BLIND,
            )
            .unwrap()
            .0,
        )
        .unwrap();
        proof["commitment"]["root"] = json!(hex(&super::tree::seal(root, 16)));
        proof["commitment"]["mass"] = json!(root.mass.to_string());
        proof["commitment"]["aggregate"] = json!(
            root.partials
                .iter()
                .map(Partial::to_json)
                .collect::<Vec<_>>()
        );
        proof["result"]["value"] = value.to_json();
        proof["result"]["text"] = json!(value.show());
        proof["id"] = json!(hex(&super::audit::id_of(&proof)));
        proof.to_string()
    }

    /// The openings the cheat gives: the leaves, each with the path its tree has, or, when
    /// `fabricate`, with the sibling at the lie's level made to state what makes the climb
    /// through the lie consistent.
    fn openings(&self, request: &Json, fabricate: bool) -> String {
        let wanted = requested(request).unwrap();
        let entry = |index: usize, point: Option<usize>| {
            let mut path: Vec<Json> = self
                .path(index)
                .iter()
                .map(|s| {
                    json!({"hash": hex(&s.hash), "partials": s.partials.iter().map(Partial::to_json).collect::<Vec<_>>(), "mass": s.mass.to_string()})
                })
                .collect();
            if fabricate && index < 2 {
                // Leaf 0 and 1 sit under the liar: say the sibling leaf is whatever makes
                // the parent come out as the liar states it.
                let liar = &self.levels[1][0];
                let own = &self.levels[0][index];
                let claimed: Vec<Partial> = liar
                    .partials
                    .iter()
                    .zip(&own.partials)
                    .map(|(p, q)| match (p, q) {
                        (Partial::Sum(Some(a)), Partial::Sum(Some(b))) => Partial::Sum(Some(Acc {
                            value: a.value.plus(b.value.negated()).unwrap(),
                            inexact: false,
                        })),
                        (Partial::Count(a), Partial::Count(b)) => Partial::Count(a - b),
                        _ => unreachable!(),
                    })
                    .collect();
                path[0]["partials"] =
                    json!(claimed.iter().map(Partial::to_json).collect::<Vec<_>>());
                path[0]["mass"] = json!((liar.mass - own.mass).to_string());
            }
            let mut value = json!({"index": index, "leaf": self.leaves[index], "path": path});
            if let Some(slot) = point {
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
}

#[test]
fn a_node_that_states_more_than_its_children_does_not_pass_even_with_every_leaf_opened() {
    // Was: the verifier took each sibling's partials from the path and the hash did not cover
    // them, so the cheat's path could state whatever made the climb through the lie consistent.
    let forged = Forged::new(1_000_000_000_000);
    let proof = forged.proof();
    // Nothing is opened yet: the proof is as consistent as it can be made, and so passes.
    assert_eq!(failing(&audited(&proof, None)), Vec::<String>::new());
    for fabricate in [false, true] {
        let request = request(&proof, 16, 0, &[7u8; 32]).unwrap();
        assert_eq!(requested(&request).unwrap().leaves.len(), 16);
        let verdict = opened(
            &proof,
            &request.to_string(),
            &forged.openings(&request, fabricate),
            &[],
        );
        let failures = failing(&verdict).join("\n");
        assert_eq!(verdict["ok"], false, "fabricate {fabricate}: {verdict}");
        assert!(
            failures.contains("does not lead to the committed root"),
            "fabricate {fabricate}: {failures}"
        );
    }
}

#[test]
fn a_node_that_states_more_than_its_children_is_found_by_draws_from_the_total() {
    // The lie weighs on the total (a node cannot state a sum larger than the mass beneath it),
    // so draws by amount land in it almost surely, and no leaf covers a point of what is not there.
    let forged = Forged::new(1_000_000_000_000);
    let proof = forged.proof();
    let mut caught = 0;
    for seed in 0u8..20 {
        let request = request(&proof, 0, 4, &[seed; 32]).unwrap();
        let verdict = opened(
            &proof,
            &request.to_string(),
            &forged.openings(&request, false),
            &[],
        );
        if verdict["ok"] == false {
            caught += 1;
        }
    }
    assert_eq!(caught, 20);
}

#[test]
fn a_sum_that_cannot_fit_in_its_mass_is_refused() {
    // Stating the lie in the sum without stating it in the mass is refused outright.
    let forged = Forged::new(0);
    let mut path = forged.path(0);
    path[1].partials[0] = Partial::Sum(Some(Acc {
        value: Dec::int(1_000_000),
        inexact: false,
    }));
    let node = Node::of_leaf(&KINDS, &Leaf::from_json(&forged.leaves[0]).unwrap()).unwrap();
    let error = climb(node, 0, 16, &path).unwrap_err();
    assert!(error.0.contains("states a sum of"), "{error}");
}

#[test]
fn an_inflated_share_makes_no_proof() {
    // Was: the commit dropped the share text, and the audit of every leaf passed.
    let mut leaves = rows(16);
    leaves[0]["shares"][0] = json!({"t": "dec", "v": "1000001.50"});
    let error = commit(
        &body("1000144.00").to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        Some(&[5u8; 32]),
        &BLIND,
    )
    .unwrap_err();
    assert!(
        error.0.contains("do not bear out") && error.0.contains("1000001.5"),
        "{error}"
    );
}

#[test]
fn a_result_formula_that_is_not_the_composed_formulas_fails_the_audit() {
    // Was: `$0 * 2` over an honest tree passed everything.
    let mut doubled = body("288.00");
    doubled["formula"]["result"] = json!("$0 * 2");
    let (proof, data) = commit(
        &doubled.to_string(),
        &serde_json::to_vec(&rows(16)).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let report = audited(&proof, None);
    let failures = failing(&report).join("\n");
    assert!(
        failures.contains("derivation: the result is $0 * 2 but the composed formula gives $0"),
        "{failures}"
    );
    // And with no derivation given, what was not derived is not passed over.
    assert!(
        failing(&audit(&proof, &Options::default()))
            .iter()
            .any(|f| f.starts_with("derivation: ") && f.contains("could not be derived"))
    );
    let _ = data;
}

#[test]
fn a_hostile_request_is_an_error_not_a_crash() {
    for (leaves, sample) in [
        (u64::MAX, 1u64 << 62),
        (1u64 << 44, 1u64 << 44),
        (10, u64::MAX),
    ] {
        let request = json!({"format": "konstruct-proof-request", "seed": "00".repeat(16),
            "root": "00".repeat(32), "mass": "0", "leaves": leaves,
            "leaf_sample": sample, "unit_sample": sample});
        let error = requested(&request).unwrap_err();
        assert!(error.0.contains("more than"), "{error}");
    }
    // A sample within bounds of a vast tree allocates what it asks for, not what the tree holds.
    let request = json!({"format": "konstruct-proof-request", "seed": "00".repeat(16),
        "root": "00".repeat(32), "mass": "5", "leaves": 1u64 << 44,
        "leaf_sample": 1000, "unit_sample": 1000});
    let wanted = requested(&request).unwrap();
    assert_eq!((wanted.leaves.len(), wanted.points.len()), (1000, 1000));
    // A seed too short or too long, and one that is not hex.
    for seed in ["00".repeat(3), "00".repeat(300), "zz".into()] {
        let request = json!({"format": "konstruct-proof-request", "seed": seed,
            "root": "00".repeat(32), "mass": "0", "leaves": 10, "leaf_sample": 1, "unit_sample": 0});
        assert!(requested(&request).is_err());
    }
}

#[test]
fn the_longest_chain_read_is_dropped_on_a_small_stack() {
    // A chain of operators is a tree as deep as it is long; where frames are large, the drop the
    // compiler writes overflowed a small stack on its own.
    let chain = format!("$0{}", " + 1".repeat(2000));
    let expression = super::expr::parse(&chain).unwrap();
    std::thread::Builder::new()
        .stack_size(64 * 1024)
        .spawn(move || drop(expression))
        .unwrap()
        .join()
        .unwrap();
}

#[test]
fn an_expression_too_long_to_read_is_refused_and_a_long_one_evaluates_on_a_small_stack() {
    let long = format!("$0{}", " + 1".repeat(400_000));
    assert!(
        super::expr::parse(&long)
            .unwrap_err()
            .0
            .contains("too long")
    );
    // Within bounds, on a thread with a small stack, as a caller's might be.
    let chain = format!("$0{}", " + 1".repeat(1500));
    let outcome = std::thread::Builder::new()
        .stack_size(256 * 1024)
        .spawn(move || {
            let expression = super::expr::parse(&chain).unwrap();
            let context = super::expr::Context {
                rows: &[],
                aggregates: &[super::value::Value::int(1)],
            };
            expression.eval(&context).unwrap()
        })
        .unwrap()
        .join()
        .unwrap();
    assert_eq!(outcome, super::value::Value::int(1501));
    // A proof whose result formula is too long fails to read; it does not crash the audit.
    let (proof, _) = commit(
        &body(HONEST).to_string(),
        &serde_json::to_vec(&rows(16)).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let mut json: Json = serde_json::from_str(&proof).unwrap();
    json["formula"]["result"] = json!(long);
    let report = audit(&json.to_string(), &Options::default());
    assert_eq!(report["ok"], false);
}

#[test]
fn an_enormous_exponent_is_refused_at_once() {
    let started = std::time::Instant::now();
    for text in ["0e2147483647", "1e2147483647", "1e-2147483647", "5e81"] {
        assert!(Dec::parse(text).is_err(), "{text}");
    }
    assert!(started.elapsed() < std::time::Duration::from_secs(1));
    assert_eq!(Dec::parse("1.5e3").unwrap(), Dec::int(1500));
}

#[test]
fn the_expected_key_is_never_printed() {
    let (proof, _) = commit(
        &body(HONEST).to_string(),
        &serde_json::to_vec(&rows(16)).unwrap(),
        Some(&[5u8; 32]),
        &BLIND,
    )
    .unwrap();
    // Where a secret was given for a public key: neither the report nor its checks contain it.
    let secret = "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60";
    let report = audited(&proof, Some(secret));
    assert_eq!(report["ok"], false);
    assert!(!report.to_string().contains(secret), "{report}");
    assert!(failing(&report).join("\n").contains("fingerprint"));
    for junk in ["not hex at all and a secret-looking text 9d61b19d", "9d61"] {
        let report = audited(&proof, Some(junk));
        assert!(!report.to_string().contains(junk), "{report}");
        assert!(failing(&report).join("\n").contains("not a public key"));
    }
}

#[test]
fn a_neighbour_row_cannot_be_confirmed_from_its_hash() {
    // The sibling hashes of a path are public; with the salt they hide the rows beside the
    // opened one from anyone who can guess them.
    let (proof, data) = commit(
        &body(HONEST).to_string(),
        &serde_json::to_vec(&rows(16)).unwrap(),
        None,
        &BLIND,
    )
    .unwrap();
    let request = request(&proof, 1, 0, &[3u8; 16]).unwrap().to_string();
    let (openings, _) = open(&request, &data).unwrap();
    let given: Json = serde_json::from_str(&openings).unwrap();
    let siblings: Vec<String> = given["openings"][0]["path"]
        .as_array()
        .unwrap()
        .iter()
        .map(|s| s["hash"].as_str().unwrap().to_string())
        .collect();
    // Every guess a holder's neighbour could be: each row with each share, without its salt.
    for guess in rows(16) {
        let mut leaf = Leaf::from_json(&guess).unwrap();
        leaf.salt = Vec::new();
        assert!(!siblings.contains(&hex(&super::tree::leaf_hash(&leaf))));
    }
    // The data file is the holder's: it carries the salts, the proof does not.
    assert!(String::from_utf8(data).unwrap().contains("\"salt\""));
    assert!(!proof.contains("\"salt\""));
}

#[test]
fn a_column_that_differs_only_in_case_from_another_is_ambiguous() {
    let row = super::value::SourceRow {
        relation: "main.payments".into(),
        values: [
            ("AMOUNT".to_string(), super::value::Value::int(1)),
            ("amount".to_string(), super::value::Value::int(2)),
        ]
        .into_iter()
        .collect(),
    };
    let context = super::expr::Context {
        rows: &[row],
        aggregates: &[],
    };
    let error = super::expr::parse("payments.amount")
        .unwrap()
        .eval(&context)
        .unwrap_err();
    assert!(error.0.contains("differ only in case"), "{error}");
}

#[test]
fn the_tolerance_of_floating_point_is_the_computation_s_not_the_author_s() {
    use super::expr::agree;
    use super::value::Value;
    let exact = Value::Num(Dec::parse("0.1").unwrap());
    let near = Value::Float(0.1 + 1e-12);
    // A computed decimal is exact: a stated float that is near is not the same number.
    assert!(!agree(&exact, &near, false));
    // A computed float is within rounding of the stated one.
    assert!(agree(&Value::Float(0.1 + 1e-12), &Value::Float(0.1), true));
    assert!(!agree(&Value::Float(0.2), &Value::Float(0.1), true));
}

#[test]
fn a_holder_cannot_ask_for_the_tolerance_by_writing_a_float() {
    // A share that the formula computes exactly is not met by a float that is near it.
    let mut near = body("3.00");
    near["result"] = json!({"value": {"t": "dec", "v": "3.00"}});
    let mut leaves = rows(3);
    leaves[0]["shares"][0] = json!({"t": "float", "v": "1.5000000001"});
    let error = commit(
        &near.to_string(),
        &serde_json::to_vec(&leaves).unwrap(),
        None,
        &BLIND,
    )
    .unwrap_err();
    assert!(error.0.contains("share 0 is"), "{error}");
    // The same leaf is accepted where the formula says it computes in floating point, and a
    // proof that says so where the composed formula does not is refused by the derivation.
    let mut floating = near.clone();
    floating["formula"]["float"] = json!(true);
    let honest = json!({"aggregates": [{"function": "SUM", "share": "payments.amount"},
        {"function": "COUNT", "share": "1"}], "result": "$0",
        "predicates": ["payments.status <> 'returned'"], "unchecked": [], "float": false});
    let (problems, _) = super::audit::compare_derived(&floating["formula"], &honest);
    assert!(
        problems.iter().any(|p| p.contains("floating point")),
        "{problems:?}"
    );
}

#[test]
fn a_panic_in_the_core_is_an_error() {
    let outcome = super::guarded::<()>(|| panic!("a bug"));
    assert!(outcome.unwrap_err().0.contains("internal error"));
    assert!(super::guarded(|| Ok(3)).is_ok());
}

#[test]
fn what_a_sample_of_amounts_finds_is_what_the_bound_says() {
    // A tenth of the total is a lie: draws of 6 find it with at least 1 - (1 - 0.05)^6.
    let forged = Forged::new(16_000_000);
    let proof = forged.proof();
    let total = forged.root().mass as f64;
    let share = 16_000_000.0 / total;
    let bound = super::sample::units_miss_bound(share, 6);
    let mut missed = 0;
    for seed in 0u16..400 {
        let mut s = [0u8; 32];
        s[..2].copy_from_slice(&seed.to_be_bytes());
        let request = request(&proof, 0, 6, &s).unwrap();
        let verdict = opened(
            &proof,
            &request.to_string(),
            &forged.openings(&request, false),
            &[],
        );
        if verdict["ok"] == true {
            missed += 1;
        }
    }
    assert!(
        f64::from(missed) / 400.0 <= bound + 0.06,
        "{missed} of 400 missed, bound {bound}"
    );
}

#[test]
fn derived_is_what_the_python_side_gives() {
    // Keeps the helper honest: the derivation of the proofs in these tests.
    assert_eq!(derived()["result"], "$0");
}

//! `assure.json`: the audit file. [`assemble`] fills in everything that is computed from what the
//! run gathered (each statement line's figure from its proof, the sample's plan and evaluation,
//! the reconciliations' arithmetic, the known misstatements, the findings and the opinion), gives
//! the file an id and signs it. [`verify`] is the third party's side: every one of those
//! computations made again from the proofs, the openings and the receipts the file names, and
//! each conclusion said to hold or not, with the reason.

use std::collections::{BTreeMap, HashMap, HashSet};

use serde_json::{Map, Value as Json, json};

use super::journal::{self, number, text};
use super::mus::{self, Item, money, plain};
use super::open;
use super::{Error, FORMAT, FORMAT_VERSION, MAX_FILE, SIGNING_DOMAIN};
use crate::proof::audit::{check_openings, read as read_proof};
use crate::proof::canonical;
use crate::proof::sign::{sign_in, verify_in};
use crate::proof::tree::{digest, hex, unhex};

/// The id of an audit file: BLAKE2b-256 over its canonical JSON without the id and signature.
pub fn id_of(body: &Json) -> [u8; 32] {
    let mut bare = body.clone();
    if let Some(map) = bare.as_object_mut() {
        map.remove("id");
        map.remove("signature");
    }
    digest(&[b"konstruct-assure-id\0", canonical(&bare).as_bytes()])
}

/// The digest of a file the audit names, such as a handshake receipt.
pub fn file_digest(text: &str) -> String {
    format!(
        "blake2b-256:{}",
        hex(&digest(&[b"konstruct-assure-file\0", text.as_bytes()]))
    )
}

fn amount(json: &Json) -> f64 {
    number(json).unwrap_or(0.0)
}

fn file<'a>(files: &'a Map<String, Json>, path: &str) -> Result<&'a str, Error> {
    files
        .get(path)
        .and_then(Json::as_str)
        .ok_or_else(|| Error::new(format!("the file {path} was not given")))
}

fn parsed(files: &Map<String, Json>, path: &str) -> Result<Json, Error> {
    serde_json::from_str(file(files, path)?)
        .map_err(|e| Error::new(format!("the file {path} is not JSON: {e}")))
}

/// What a proof states of its figure.
fn facts(proof: &Json) -> Json {
    json!({
        "value": proof["result"]["text"],
        "id": proof["id"],
        "root": proof["commitment"]["root"],
        "leaves": proof["commitment"]["leaves"],
        "digest": proof["formula"]["digest"],
        "formula": proof["formula"]["composed"],
        "signer": proof["signature"]["public_key"],
    })
}

/// The population a proof's tree weighs, in the unit of its amounts.
fn population(proof: &Json) -> f64 {
    proof["commitment"]["mass"]
        .as_str()
        .and_then(|m| m.parse::<u128>().ok())
        .map_or(0.0, |m| m as f64 / 1e6)
}

/// The sample's items as the evaluation counts them: each leaf once, however many points cover it.
fn items_of(sampling: &Json) -> Vec<Item> {
    let mut seen = HashSet::new();
    sampling["items"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|item| seen.insert(item["index"].as_u64().unwrap_or(u64::MAX)))
        .map(|item| Item {
            book: amount(&item["book"]),
            audited: amount(&item["audited"]),
            known: item["known"].as_bool().unwrap_or(false),
        })
        .collect()
}

fn reconcile(rec: &Json) -> Json {
    let ledger = amount(&rec["ledger_total"]);
    let matched = amount(&rec["matched_total"]);
    let counterparty = number(&rec["counterparty_total"]);
    let ledger_only = ledger - matched;
    let counterparty_only = counterparty.map(|c| c - matched);
    let unreconciled = ledger_only.abs() + counterparty_only.map_or(0.0, f64::abs);
    let mut arithmetic = vec![format!(
        "in the ledger and not confirmed = ledger {} - matched {} = {}",
        money(ledger),
        money(matched),
        money(ledger_only)
    )];
    if let (Some(c), Some(only)) = (counterparty, counterparty_only) {
        arithmetic.push(format!(
            "held by the counterparty and not in the ledger = their total {} - matched {} = {}",
            money(c),
            money(matched),
            money(only)
        ));
    }
    arithmetic.push(format!("unreconciled difference = {}", money(unreconciled)));
    json!({
        "ledger_only": plain(ledger_only),
        "counterparty_only": counterparty_only.map(plain),
        "unreconciled": plain(unreconciled),
        "arithmetic": arithmetic,
    })
}

/// Everything the opinion and the findings rest on, computed from the file's own records.
fn derive(body: &mut Json, files: &Map<String, Json>) -> Result<(), Error> {
    // Each statement line's figure, from its proof.
    if let Some(lines) = body["lines"].as_array_mut() {
        for line in lines {
            if let Some(path) = line["proof"].as_str().map(str::to_string) {
                let proof = parsed(files, &path)?;
                line["figure"] = facts(&proof);
            }
        }
    }
    // The sample's plan and evaluation.
    if body["sampling"].is_object() {
        let path = body["sampling"]["proof"].as_str().unwrap_or("").to_string();
        let proof = parsed(files, &path)?;
        let plan = mus::plan(
            population(&proof),
            amount(&body["materiality"]),
            amount(&body["expected"]),
            body["confidence"].as_f64().unwrap_or(0.95),
        )?;
        let size = plan["size"].as_u64().unwrap_or(0);
        let extra =
            unhex(body["sampling"]["auditor_seed"].as_str().unwrap_or("")).unwrap_or_default();
        let request = mus::request(file(files, &path)?, size, &extra)?;
        let evaluation = mus::evaluate(
            &items_of(&body["sampling"]),
            population(&proof),
            size,
            body["confidence"].as_f64().unwrap_or(0.95),
        )?;
        let sampling = &mut body["sampling"];
        sampling["plan"] = plan;
        sampling["request"] = request;
        sampling["evaluation"] = evaluation;
    }
    if let Some(recs) = body["reconciliations"].as_array_mut() {
        for rec in recs {
            rec["result"] = reconcile(rec);
            if let Some(path) = rec["receipt"].as_str() {
                rec["receipt_digest"] = json!(file_digest(file(files, path)?));
            }
        }
    }
    let opinion = opinion(body);
    body["findings"] = findings(body);
    body["opinion"] = opinion;
    Ok(())
}

fn line_by_key<'a>(body: &'a Json, key: &str) -> Option<&'a Json> {
    body["lines"]
        .as_array()?
        .iter()
        .find(|l| l["key"].as_str() == Some(key))
}

/// The findings: each journal test that flagged a line, each misstatement the sample found, and
/// each reconciliation that does not reconcile, with the files that show it.
fn findings(body: &Json) -> Json {
    let mut found = Vec::new();
    let sampling = &body["sampling"];
    if sampling.is_object() {
        // A leaf as large as the interval is drawn more than once; it is one item of the ledger.
        let mut seen = HashSet::new();
        let wrong: Vec<&Json> = sampling["items"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|i| (amount(&i["book"]) - amount(&i["audited"])).abs() >= 0.005)
            .filter(|i| seen.insert(i["index"].as_u64()))
            .collect();
        if !wrong.is_empty() {
            let total: f64 = wrong
                .iter()
                .map(|i| amount(&i["book"]) - amount(&i["audited"]))
                .sum();
            found.push(json!({
                "procedure": "sample",
                "title": format!("The sample of {} found {} item(s) the evidence does not support",
                                 sampling["line"].as_str().unwrap_or("the line"), wrong.len()),
                "amount": plain(total),
                "detail": format!("projected to an upper misstatement limit of {} at the stated confidence",
                                  money(amount(&sampling["evaluation"]["upper_limit"]))),
                "links": {"proof": sampling["proof"], "openings": sampling["openings"],
                          "evidence": sampling["evidence"]["openings"]},
                "items": wrong.iter().map(|i| json!({"entry": i["entry"], "line": i["line"],
                    "book": i["book"], "audited": i["audited"], "reason": i["reason"]})).collect::<Vec<_>>(),
            }));
        }
    }
    let journal = &body["journal"];
    for test in journal["result"]["tests"].as_array().into_iter().flatten() {
        let count = test["count"].as_u64().unwrap_or(0);
        if count == 0 {
            continue;
        }
        found.push(json!({
            "procedure": format!("journal:{}", test["name"].as_str().unwrap_or("")),
            "title": format!("{}: {count} line(s)", test["title"].as_str().unwrap_or("")),
            "kind": test["kind"],
            "amount": test["revenue_amount"],
            "detail": test["flagged"].as_array().into_iter().flatten().take(5)
                .map(|f| format!("entry {} line {}: {}", f["entry"].as_str().unwrap_or(""),
                                 f["line"].as_str().unwrap_or(""), f["detail"].as_str().unwrap_or("")))
                .collect::<Vec<_>>().join("; "),
            "links": {"proof": journal["proof"], "openings": journal["openings"]},
            "items": test["flagged"].as_array().into_iter().flatten()
                .map(|f| json!({"entry": f["entry"], "line": f["line"], "amount": f["amount"],
                                "account": f["account"]}))
                .collect::<Vec<_>>(),
        }));
    }
    for rec in body["reconciliations"].as_array().into_iter().flatten() {
        let unreconciled = amount(&rec["result"]["unreconciled"]);
        if unreconciled < 0.005 {
            continue;
        }
        found.push(json!({
            "procedure": format!("reconciliation:{}", rec["name"].as_str().unwrap_or("")),
            "title": format!("{} does not reconcile: {} unreconciled",
                             rec["title"].as_str().unwrap_or(""), money(unreconciled)),
            "amount": plain(unreconciled),
            "detail": rec["result"]["arithmetic"].as_array().into_iter().flatten()
                .filter_map(Json::as_str).collect::<Vec<_>>().join("; "),
            "links": {"proof": line_by_key(body, rec["line"].as_str().unwrap_or("")).map(|l| l["proof"].clone()),
                      "receipt": rec["receipt"]},
        }));
    }
    for (index, finding) in found.iter_mut().enumerate() {
        finding["id"] = json!(format!("f{}", index + 1));
    }
    Json::Array(found)
}

/// The opinion: unmodified when every required procedure was done and the misstatement the
/// statements may hold (the sample's upper limit, the known misstatements and the unreconciled
/// differences, added) is within materiality; otherwise qualified, with each reason.
fn opinion(body: &Json) -> Json {
    let materiality = amount(&body["materiality"]);
    let confidence = body["confidence"].as_f64().unwrap_or(0.95);
    let mut components = Vec::new();
    let mut scope = Vec::new();
    for line in body["lines"].as_array().into_iter().flatten() {
        if line["status"].as_str() != Some("proved") {
            scope.push(format!(
                "{} is not proved: {}",
                line["title"].as_str().unwrap_or(""),
                line["reason"].as_str().unwrap_or("it was not computed")
            ));
        }
    }
    let sampling = &body["sampling"];
    if sampling.is_object() {
        let upper = amount(&sampling["evaluation"]["upper_limit"]);
        components.push(json!({"name": "sample", "amount": plain(upper),
            "text": format!("an upper misstatement limit of {} from the sample of {}", money(upper),
                            sampling["line"].as_str().unwrap_or("revenue"))}));
    } else {
        scope.push(format!(
            "no sample was drawn: {}",
            body["sampling_reason"]
                .as_str()
                .unwrap_or("the line to sample is not proved")
        ));
    }
    if body["journal"]["result"].is_object() {
        let known = amount(&body["journal"]["result"]["known_misstatement"]);
        if known >= 0.005 {
            components.push(json!({"name": "journal", "amount": plain(known),
                "text": format!("known misstatements of {} the journal tests found", money(known))}));
        }
    } else {
        scope.push("the journal entry tests were not run".to_string());
    }
    let recs: Vec<&Json> = body["reconciliations"]
        .as_array()
        .into_iter()
        .flatten()
        .collect();
    for (wanted, what) in [
        ("cash_receipts", "cash receipts"),
        ("receivables", "receivables"),
    ] {
        if !recs.iter().any(|r| r["line"].as_str() == Some(wanted)) {
            scope.push(format!(
                "the {what} were not reconciled to an independent total"
            ));
        }
    }
    for rec in &recs {
        let unreconciled = amount(&rec["result"]["unreconciled"]);
        if unreconciled >= 0.005 {
            components.push(
                json!({"name": format!("reconciliation:{}", rec["name"].as_str().unwrap_or("")),
                "amount": plain(unreconciled),
                "text": format!("{} of {} unreconciled", money(unreconciled),
                                rec["title"].as_str().unwrap_or("").to_lowercase())}),
            );
        }
    }
    let total: f64 = components.iter().map(|c| amount(&c["amount"])).sum();
    let over = total > materiality;
    let percent = format!("{:.0}%", confidence * 100.0);
    let reasons: Vec<String> = components
        .iter()
        .filter(|_| over)
        .filter_map(|c| c["text"].as_str().map(str::to_string))
        .chain(scope.iter().cloned())
        .collect();
    let (kind, line) = if !over && scope.is_empty() {
        (
            "unmodified",
            format!(
                "Opinion: unmodified. The statement lines are proved over their rows, and the \
                 misstatement they may hold, at most {} at {percent} confidence, is within \
                 materiality of {}.",
                money(total),
                money(materiality)
            ),
        )
    } else if over {
        (
            "qualified",
            format!(
                "Opinion: qualified. The statements may be misstated by up to {} at {percent} \
                 confidence, above materiality of {}: {}.",
                money(total),
                money(materiality),
                reasons.join("; ")
            ),
        )
    } else {
        (
            "qualified",
            format!(
                "Opinion: qualified. The misstatement found, at most {} at {percent} confidence, \
                 is within materiality of {}, but the audit is incomplete: {}.",
                money(total),
                money(materiality),
                scope.join("; ")
            ),
        )
    };
    json!({
        "kind": kind,
        "line": line,
        "total": plain(total),
        "materiality": plain(materiality),
        "components": components,
        "scope": scope,
        "reasons": reasons,
    })
}

/// The text of `assure.json` from what the run gathered, naming its proofs, openings and receipts
/// in `files` (`{path: text}`), signed with the 32-byte `seed` when one is given.
pub fn assemble(
    manifest: &Json,
    files: &Map<String, Json>,
    seed: Option<&[u8]>,
) -> Result<String, Error> {
    let mut body = manifest.clone();
    if !body.is_object() {
        return Err(Error::new("the manifest is an object"));
    }
    body["format"] = json!(FORMAT);
    body["format_version"] = json!(FORMAT_VERSION);
    derive(&mut body, files)?;
    let id = id_of(&body);
    body["id"] = json!(hex(&id));
    if let Some(seed) = seed {
        let (public, signature) = sign_in(SIGNING_DOMAIN, seed, &id)?;
        body["signature"] = json!({"algorithm": "ed25519", "public_key": hex(&public),
                                   "signature": hex(&signature)});
    }
    serde_json::to_string_pretty(&body)
        .map(|t| t + "\n")
        .map_err(|e| Error::new(e.to_string()))
}

// The third party's check

struct Checks {
    list: Vec<Json>,
}

impl Checks {
    fn add(&mut self, name: &str, holds: bool, message: impl Into<String>) -> bool {
        self.list.push(
            json!({"name": name, "status": if holds { "pass" } else { "fail" },
                              "message": message.into()}),
        );
        holds
    }
    fn skip(&mut self, name: &str, message: impl Into<String>) {
        self.list
            .push(json!({"name": name, "status": "skip", "message": message.into()}));
    }
}

fn same(a: &Json, b: &Json) -> bool {
    canonical(a) == canonical(b)
}

fn signature(
    body: &Json,
    id: &[u8],
    expected: Option<&str>,
    allow_unsigned: bool,
    checks: &mut Checks,
) {
    let signer = body["signature"]["public_key"].as_str();
    let Some((public, sig)) = signer.zip(body["signature"]["signature"].as_str()) else {
        if allow_unsigned && expected.is_none() {
            checks.skip(
                "signature",
                "the file is not signed: trust it only through an id published where you trust it",
            );
        } else {
            checks.add(
                "signature",
                false,
                "the file is not signed, so nothing shows who made it; --allow-unsigned checks it anyway",
            );
        }
        return;
    };
    let valid = match (unhex(public), unhex(sig)) {
        (Some(p), Some(s)) => verify_in(SIGNING_DOMAIN, &p, id, &s).is_ok(),
        _ => false,
    };
    if !valid {
        checks.add("signature", false, "the signature does not match the file");
    } else if expected.is_some_and(|e| !e.eq_ignore_ascii_case(public)) {
        checks.add(
            "signature",
            false,
            "the file is signed, but not by the key you gave",
        );
    } else {
        let short: String = public.chars().take(16).collect();
        checks.add("signature", true, format!("signed by the key {short}"));
    }
}

fn openings_by_index(text: &str) -> Result<HashMap<u64, Json>, Error> {
    let json: Json = serde_json::from_str(text)
        .map_err(|e| Error::new(format!("the openings are not JSON: {e}")))?;
    let mut map = HashMap::new();
    for entry in json["openings"].as_array().into_iter().flatten() {
        if let Some(index) = entry["index"].as_u64() {
            map.insert(index, entry.clone());
        }
    }
    Ok(map)
}

fn sample_checks(body: &Json, files: &Map<String, Json>, checks: &mut Checks) -> Result<(), Error> {
    let sampling = &body["sampling"];
    let path = sampling["proof"].as_str().unwrap_or("");
    let proof_text = file(files, path)?;
    let proof = parsed(files, path)?;
    let confidence = body["confidence"].as_f64().unwrap_or(0.95);
    let plan = mus::plan(
        population(&proof),
        amount(&body["materiality"]),
        amount(&body["expected"]),
        confidence,
    )?;
    checks.add(
        "sample size",
        same(&plan, &sampling["plan"]),
        if same(&plan, &sampling["plan"]) {
            format!(
                "{} items, from the population the proof commits to, materiality and confidence",
                plan["size"]
            )
        } else {
            "the sample's size or interval is not what its population, materiality and confidence give"
                .to_string()
        },
    );
    let size = plan["size"].as_u64().unwrap_or(0);
    let extra = unhex(sampling["auditor_seed"].as_str().unwrap_or("")).unwrap_or_default();
    let request = mus::request(proof_text, size, &extra)?;
    let drawn = same(&request, &sampling["request"]);
    checks.add(
        "sample draw",
        drawn,
        if drawn {
            "the points are reproduced from the commitment's root and the seed".to_string()
        } else {
            "the sample request is not the one the commitment's root and seed give: the seed or the \
             points were changed"
                .to_string()
        },
    );
    let openings_path = sampling["openings"].as_str().unwrap_or("");
    let openings_text = file(files, openings_path)?;
    let report = check_openings(
        proof_text,
        &serde_json::to_string(&request).unwrap_or_default(),
        openings_text,
        &crate::proof::audit::Options {
            expected_key: None,
            accept: &["*".to_string()],
            derived: None,
        },
    );
    let opened_ok = report["ok"].as_bool().unwrap_or(false);
    let failures: Vec<String> = report["checks"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|c| c["status"] == "fail")
        .filter_map(|c| c["message"].as_str().map(str::to_string))
        .collect();
    checks.add(
        "sample openings",
        opened_ok,
        if opened_ok {
            format!(
                "each of the {size} points is opened to the leaf that covers it, under the root"
            )
        } else {
            failures.join("; ")
        },
    );
    // Each item against the leaf its point opened, and its evidence against the customer master.
    let given: Json = serde_json::from_str(openings_text).unwrap_or(Json::Null);
    let by_slot: HashMap<u64, &Json> = given["units"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|u| u["slot"].as_u64().map(|s| (s, u)))
        .collect();
    let columns = &body["journal"]["config"]["columns"];
    let col = |k: &str| columns[k].as_str().unwrap_or(k).to_string();
    let evidence = &sampling["evidence"];
    let customer_proof = evidence["proof"]
        .as_str()
        .map(|p| file(files, p).and_then(open::proof))
        .transpose()?;
    let customer_openings = evidence["openings"]
        .as_str()
        .map(|p| file(files, p).and_then(openings_by_index))
        .transpose()?
        .unwrap_or_default();
    let known: HashSet<(String, String)> = body["journal"]["result"]["known_lines"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|p| {
            (
                p[0].as_str().unwrap_or("").to_string(),
                p[1].as_str().unwrap_or("").to_string(),
            )
        })
        .collect();
    let read = read_proof(proof_text)?;
    let mut problems = Vec::new();
    let items = sampling["items"].as_array().cloned().unwrap_or_default();
    if items.len() as u64 != size {
        problems.push(format!("{} items for {size} points", items.len()));
    }
    for item in &items {
        let slot = item["slot"].as_u64().unwrap_or(u64::MAX);
        let label = format!("item {slot}");
        let Some(unit) = by_slot.get(&slot) else {
            problems.push(format!("{label}: no opening"));
            continue;
        };
        let (rows, shares) = match open::checked(&read, unit, None) {
            Ok(found) => found,
            Err(error) => {
                problems.push(format!("{label}: {}", error.0));
                continue;
            }
        };
        let row = rows.first().cloned().unwrap_or(Json::Null);
        let book = shares.first().and_then(number).map(plain);
        if book.as_deref() != item["book"].as_str()
            || unit["index"].as_u64() != item["index"].as_u64()
        {
            problems.push(format!(
                "{label}: the book value or leaf is not the opened one"
            ));
            continue;
        }
        let entry = text(&row[col("entry")]).unwrap_or_default();
        let line = text(&row[col("line")]).unwrap_or_default();
        if item["entry"].as_str() != Some(entry.as_str())
            || item["line"].as_str() != Some(line.as_str())
        {
            problems.push(format!("{label}: names another entry than the opened row"));
        }
        if item["known"].as_bool().unwrap_or(false) != known.contains(&(entry, line)) {
            problems.push(format!(
                "{label}: counted as known where the journal tests do not, or the reverse"
            ));
        }
        let supported = item["supported"].as_bool().unwrap_or(false);
        let expected_audit = if supported {
            item["book"].as_str().unwrap_or("").to_string()
        } else {
            plain(0.0)
        };
        if item["audited"].as_str() != Some(expected_audit.as_str()) {
            problems.push(format!(
                "{label}: its audited value is not what its evidence gives"
            ));
        }
        if supported {
            let customer = text(&row[col("customer")]).unwrap_or_default();
            let reference = text(&row[col("reference")]).unwrap_or_default();
            let backed = !reference.is_empty()
                && item["evidence_index"]
                    .as_u64()
                    .and_then(|i| customer_openings.get(&i))
                    .zip(customer_proof.as_ref())
                    .and_then(|(opening, proof)| open::checked(proof, opening, None).ok())
                    .is_some_and(|(rows, _)| {
                        rows.iter().any(|r| {
                            text(&r[evidence["column"].as_str().unwrap_or("customer_id")])
                                .as_deref()
                                == Some(customer.as_str())
                        })
                    });
            if !backed {
                problems.push(format!(
                    "{label}: supported, but no opening of the customer master shows its customer"
                ));
            }
        }
    }
    let ok = problems.is_empty();
    checks.add(
        "sample evidence",
        ok,
        if ok {
            "each item's book value is its opened leaf's, and each supported item's customer is \
             opened from the committed customer master"
                .to_string()
        } else {
            problems.into_iter().take(8).collect::<Vec<_>>().join("; ")
        },
    );
    let evaluation = mus::evaluate(&items_of(sampling), population(&proof), size, confidence)?;
    let held = same(&evaluation, &sampling["evaluation"]);
    checks.add(
        "projection",
        held,
        if held {
            format!(
                "the upper misstatement limit {} is what the sample's items give",
                money(amount(&evaluation["upper_limit"]))
            )
        } else {
            format!(
                "the projection is not what the sample's items give: they give an upper limit of {}",
                money(amount(&evaluation["upper_limit"]))
            )
        },
    );
    Ok(())
}

fn journal_checks(
    body: &Json,
    files: &Map<String, Json>,
    checks: &mut Checks,
) -> Result<(), Error> {
    let journal = &body["journal"];
    let proof = open::proof(file(files, journal["proof"].as_str().unwrap_or(""))?)?;
    let openings = openings_by_index(file(files, journal["openings"].as_str().unwrap_or(""))?)?;
    let config = &journal["config"];
    let columns = &config["columns"];
    let col = |k: &str| columns[k].as_str().unwrap_or(k).to_string();
    let mut rows: BTreeMap<(String, String), Json> = BTreeMap::new();
    let mut problems = Vec::new();
    for (index, opening) in &openings {
        match open::checked(&proof, opening, None) {
            Ok((found, _)) => {
                for row in found {
                    let key = (
                        text(&row[col("entry")]).unwrap_or_default(),
                        text(&row[col("line")]).unwrap_or_default(),
                    );
                    rows.insert(key, row);
                }
            }
            Err(error) => problems.push(format!("leaf {index}: {}", error.0)),
        }
    }
    let mut checked = 0usize;
    let mut known = 0.0f64;
    let mut counted = HashSet::new();
    let revenue: HashSet<String> = config["revenue_accounts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Json::as_str)
        .map(str::to_lowercase)
        .collect();
    for test in journal["result"]["tests"].as_array().into_iter().flatten() {
        let name = test["name"].as_str().unwrap_or("");
        let mut amount_on_revenue = 0.0;
        for item in test["flagged"].as_array().into_iter().flatten() {
            let key = (
                item["entry"].as_str().unwrap_or("").to_string(),
                item["line"].as_str().unwrap_or("").to_string(),
            );
            let Some(row) = rows.get(&key) else {
                problems.push(format!(
                    "{name}: entry {} line {} is not opened from the journal's commitment",
                    key.0, key.1
                ));
                continue;
            };
            if let Err(why) = journal::recheck(name, item, row, config) {
                problems.push(format!("{name}: entry {} line {}: {why}", key.0, key.1));
                continue;
            }
            if name == "duplicate" {
                let earlier = item["duplicate_of"].as_str().unwrap_or("");
                let original = rows
                    .iter()
                    .find(|((e, _), r)| {
                        e == earlier && journal::recheck_pair(row, r, config).is_ok()
                    })
                    .map(|(_, r)| r);
                if original.is_none() {
                    problems.push(format!(
                        "duplicate: entry {} has no opened original in entry {earlier} with the same key",
                        key.0
                    ));
                    continue;
                }
            }
            checked += 1;
            let value = amount(&item["amount"]);
            if text(&row[col("account")]).is_some_and(|a| revenue.contains(&a.to_lowercase())) {
                amount_on_revenue += value;
                if test["kind"] == "misstatement" && counted.insert(key) {
                    known += value;
                }
            }
        }
        if plain(amount_on_revenue) != test["revenue_amount"].as_str().unwrap_or("") {
            problems.push(format!(
                "{name}: the flagged lines on revenue add to {}, not the {} stated",
                money(amount_on_revenue),
                test["revenue_amount"].as_str().unwrap_or("")
            ));
        }
    }
    let stated = journal["result"]["known_misstatement"]
        .as_str()
        .unwrap_or("");
    if plain(known) != stated {
        problems.push(format!(
            "the known misstatement is {} by the flags, not the {stated} stated",
            money(known)
        ));
    }
    let ok = problems.is_empty();
    checks.add(
        "journal tests",
        ok,
        if ok {
            format!(
                "{checked} flagged line(s) are opened from the journal's commitment and meet their \
                 test's rule; the known misstatement {} is what the flags add to",
                money(known)
            )
        } else {
            problems.into_iter().take(8).collect::<Vec<_>>().join("; ")
        },
    );
    Ok(())
}

/// The third party's report on an audit file, as JSON: its text, each file it names (`{path:
/// text}`), each proof's audit report by its path, the key it must be signed by, and whether an
/// unsigned file is checked at all.
pub fn verify(
    text: &str,
    files: &Map<String, Json>,
    audits: &Map<String, Json>,
    expected: Option<&str>,
    allow_unsigned: bool,
) -> Json {
    let mut checks = Checks { list: Vec::new() };
    if text.len() > MAX_FILE {
        checks.add(
            "structure",
            false,
            "the file is larger than an audit file may be",
        );
        return finish(checks, None);
    }
    let body: Json = match serde_json::from_str(text) {
        Ok(body @ Json::Object(_)) => body,
        _ => {
            checks.add("structure", false, "the file is not a JSON object");
            return finish(checks, None);
        }
    };
    let version = body["format_version"].as_u64().unwrap_or(0);
    if body["format"] != FORMAT || !(1..=FORMAT_VERSION).contains(&version) {
        checks.add(
            "structure",
            false,
            format!("this is not an audit file this Konstruct reads (format {FORMAT}, versions 1 to {FORMAT_VERSION})"),
        );
        return finish(checks, Some(&body));
    }
    checks.add("structure", true, format!("{FORMAT}, version {version}"));
    let id = id_of(&body);
    let id_ok = body["id"].as_str() == Some(hex(&id).as_str());
    checks.add(
        "id",
        id_ok,
        if id_ok {
            "the contents hash to the id".to_string()
        } else {
            "the contents do not hash to the id: the file was changed after it was made".to_string()
        },
    );
    signature(&body, &id, expected, allow_unsigned, &mut checks);
    // Each line against its proof and the proof's own audit.
    let mut line_problems = Vec::new();
    let mut proved = 0;
    for line in body["lines"].as_array().into_iter().flatten() {
        let title = line["title"].as_str().unwrap_or("");
        let Some(path) = line["proof"].as_str() else {
            continue;
        };
        match parsed(files, path) {
            Ok(proof) => {
                if !same(&facts(&proof), &line["figure"]) {
                    line_problems.push(format!("{title}: the figure is not what its proof states"));
                } else if !audits
                    .get(path)
                    .and_then(|a| a["ok"].as_bool())
                    .unwrap_or(false)
                {
                    let why = audits
                        .get(path)
                        .map(|a| {
                            a["checks"]
                                .as_array()
                                .into_iter()
                                .flatten()
                                .filter(|c| c["status"] == "fail")
                                .filter_map(|c| c["message"].as_str())
                                .collect::<Vec<_>>()
                                .join("; ")
                        })
                        .unwrap_or_else(|| "it was not audited".into());
                    line_problems.push(format!("{title}: its proof fails its audit: {why}"));
                } else if body["signature"]["public_key"].is_string()
                    && proof["signature"]["public_key"] != body["signature"]["public_key"]
                {
                    line_problems.push(format!("{title}: its proof is signed by another key"));
                } else {
                    proved += 1;
                }
            }
            Err(error) => line_problems.push(format!("{title}: {}", error.0)),
        }
    }
    for item in body["evidence"].as_array().into_iter().flatten() {
        let key = item["key"].as_str().unwrap_or("");
        let path = item["proof"].as_str().unwrap_or("");
        if audits
            .get(path)
            .and_then(|a| a["ok"].as_bool())
            .unwrap_or(false)
        {
            proved += 1;
        } else {
            line_problems.push(format!(
                "the proof of the {key} fails its audit or is missing"
            ));
        }
    }
    let ok = line_problems.is_empty();
    checks.add(
        "proofs",
        ok,
        if ok {
            format!("{proved} proof(s) hold, and each figure is the one its proof proves")
        } else {
            line_problems.join("; ")
        },
    );
    if body["sampling"].is_object() {
        if let Err(error) = sample_checks(&body, files, &mut checks) {
            checks.add("sample", false, error.0);
        }
    } else {
        checks.skip("sample", "no sample was drawn");
    }
    if body["journal"]["result"].is_object() {
        if let Err(error) = journal_checks(&body, files, &mut checks) {
            checks.add("journal tests", false, error.0);
        }
    } else {
        checks.skip("journal tests", "the journal entry tests were not run");
    }
    // The reconciliations: the ledger's side is a proven figure, the receipt is the one named.
    let mut rec_problems = Vec::new();
    let mut recs = 0;
    for rec in body["reconciliations"].as_array().into_iter().flatten() {
        let name = rec["name"].as_str().unwrap_or("");
        let proven = line_by_key(&body, rec["line"].as_str().unwrap_or(""))
            .map(|l| l["figure"]["value"].clone());
        if proven.as_ref().and_then(number).map(plain).as_deref() != rec["ledger_total"].as_str() {
            rec_problems.push(format!(
                "{name}: the ledger's total is not its line's proven figure"
            ));
        }
        match rec["receipt"].as_str().map(|p| file(files, p)) {
            Some(Ok(receipt))
                if Some(file_digest(receipt).as_str()) == rec["receipt_digest"].as_str() => {}
            Some(Ok(_)) => rec_problems.push(format!(
                "{name}: the receipt is not the one the file records"
            )),
            Some(Err(error)) => rec_problems.push(format!("{name}: {}", error.0)),
            None => rec_problems.push(format!("{name}: no receipt is named")),
        }
        if !same(&reconcile(rec), &rec["result"]) {
            rec_problems.push(format!(
                "{name}: the unreconciled difference is not what its totals give ({})",
                money(amount(&reconcile(rec)["unreconciled"]))
            ));
        }
        recs += 1;
    }
    if recs == 0 {
        checks.skip("reconciliations", "no reconciliation was made");
    } else {
        let ok = rec_problems.is_empty();
        checks.add(
            "reconciliations",
            ok,
            if ok {
                format!(
                    "{recs} reconciliation(s): each ledger total is a proven figure, each receipt is \
                     the one recorded and each difference is what the totals give"
                )
            } else {
                rec_problems.join("; ")
            },
        );
    }
    let again = opinion(&body);
    let held = same(&again, &body["opinion"]) && same(&findings(&body), &body["findings"]);
    checks.add(
        "opinion",
        held,
        if held {
            "the opinion and findings are what the file's computations give".to_string()
        } else {
            format!(
                "the opinion is not what the file's computations give, which is: {}",
                again["line"].as_str().unwrap_or("")
            )
        },
    );
    finish(checks, Some(&body))
}

fn finish(checks: Checks, body: Option<&Json>) -> Json {
    let ok = checks.list.iter().all(|c| c["status"] != "fail");
    let failed: Vec<String> = checks
        .list
        .iter()
        .filter(|c| c["status"] == "fail")
        .filter_map(|c| c["name"].as_str().map(str::to_string))
        .collect();
    let opinion = body
        .map(|b| b["opinion"]["line"].clone())
        .unwrap_or(Json::Null);
    let headline = if ok {
        format!(
            "Every conclusion holds: {}",
            opinion.as_str().unwrap_or("the file states no opinion")
        )
    } else {
        format!(
            "The audit file does not hold: {} failed.",
            failed.join(", ")
        )
    };
    json!({
        "ok": ok,
        "headline": headline,
        "opinion": opinion,
        "id": body.map(|b| b["id"].clone()),
        "signed": body.is_some_and(|b| b["signature"].is_object()),
        "public_key": body.map(|b| b["signature"]["public_key"].clone()),
        "checks": checks.list,
        "failed": failed,
    })
}

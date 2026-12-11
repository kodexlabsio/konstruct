//! `assure.json`: the audit file. [`assemble`] fills in everything that is computed from what the
//! run gathered (each statement line's figure from its proof, the sample's plan and evaluation,
//! the reconciliations' arithmetic, the known misstatements, the findings and the opinion), gives
//! the file an id and signs it. [`verify`] is the third party's side: every one of those
//! computations made again from the proofs, the openings and the receipts the file names, and
//! each conclusion said to hold or not, with the reason.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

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
    // Each evidence population's figure, so the signed body records its proof's id and root.
    if let Some(items) = body["evidence"].as_array_mut() {
        for item in items {
            if let Some(path) = item["proof"].as_str().map(str::to_string) {
                let proof = parsed(files, &path)?;
                item["figure"] = facts(&proof);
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

/// What makes the journal tests incomplete: a standard test that is missing, did not run, was
/// turned off or was given another kind than its standard one.
fn journal_scope(result: &Json) -> Vec<String> {
    let standard = journal::defaults();
    let tests: Vec<&Json> = result["tests"].as_array().into_iter().flatten().collect();
    let mut scope = Vec::new();
    for name in journal::TESTS {
        let Some(test) = tests.iter().find(|t| t["name"].as_str() == Some(name)) else {
            scope.push(format!("the journal test {name} was not run"));
            continue;
        };
        if test["enabled"].as_bool() != Some(true) {
            scope.push(format!("the journal test {name} was turned off"));
        } else if let Some(note) = test["note"].as_str() {
            scope.push(format!("the journal test {name} was {note}"));
        }
        if test["kind"] != standard[name]["kind"] {
            scope.push(format!(
                "the journal test {name} was reclassified as {}",
                test["kind"].as_str().unwrap_or("something else")
            ));
        }
    }
    scope
}

/// The journal's settings that are not the standard ones: a test run with another setting makes
/// the audit incomplete (the first list); the columns, revenue accounts and support relations a
/// company names for its own journal are stated in the opinion (the second).
fn journal_settings(config: &Json) -> (Vec<String>, Vec<String>) {
    let shown = |value: &Json| {
        if value.is_null() {
            "unset".to_string()
        } else {
            canonical(value)
        }
    };
    let mut scope = Vec::new();
    let mut stated = Vec::new();
    for (path, test, value, standard) in journal::departures(config) {
        let change = format!(
            "{path} = {}, not the standard {}",
            shown(&value),
            shown(&standard)
        );
        match test {
            Some(test) => scope.push(format!("the journal test {test} was run with {change}")),
            None => stated.push(change),
        }
    }
    (scope, stated)
}

/// `items` as prose: `a`, `a and b`, `a, b and c`.
fn listed(items: &[String]) -> String {
    match items {
        [] => String::new(),
        [one] => one.clone(),
        [rest @ .., last] => format!("{} and {last}", rest.join(", ")),
    }
}

/// The opinion: unmodified when every required procedure was done and the misstatement the
/// statements may hold (the sample's upper limit, the known misstatements and the unreconciled
/// differences, added) is within materiality; otherwise qualified, with each reason.
fn opinion(body: &Json) -> Json {
    let materiality = amount(&body["materiality"]);
    let confidence = body["confidence"].as_f64().unwrap_or(0.95);
    let mut components = Vec::new();
    let mut scope = Vec::new();
    let mut settings = Vec::new();
    // The lines the opinion covers, named in its first line, so a request that left a line out
    // shows there.
    let covered: Vec<String> = body["lines"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|l| l["status"].as_str() == Some("proved"))
        .filter_map(|l| l["title"].as_str().map(str::to_string))
        .collect();
    let on = if covered.is_empty() {
        "on no statement line proved".to_string()
    } else {
        format!("on the statement lines {}", listed(&covered))
    };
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
        scope.extend(journal_scope(&body["journal"]["result"]));
        let (changed, named) = journal_settings(&body["journal"]["config"]);
        scope.extend(changed);
        settings = named;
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
    let (kind, mut line) = if !over && scope.is_empty() && !covered.is_empty() {
        (
            "unmodified",
            format!(
                "Opinion: unmodified, {on}. They are proved over their rows, and the \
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
                "Opinion: qualified, {on}. The statements may be misstated by up to {} at \
                 {percent} confidence, above materiality of {}: {}.",
                money(total),
                money(materiality),
                reasons.join("; ")
            ),
        )
    } else {
        (
            "qualified",
            format!(
                "Opinion: qualified, {on}. The misstatement found, at most {} at {percent} \
                 confidence, is within materiality of {}, but the audit is incomplete: {}.",
                money(total),
                money(materiality),
                scope.join("; ")
            ),
        )
    };
    if !settings.is_empty() {
        line.push_str(&format!(
            " The journal was read with {}.",
            settings.join("; ")
        ));
    }
    json!({
        "kind": kind,
        "line": line,
        "total": plain(total),
        "materiality": plain(materiality),
        "components": components,
        "scope": scope,
        "reasons": reasons,
        "settings": settings,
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

/// The openings of a file, by leaf index in order, refused when there are more than any audit opens.
fn openings_by_index(text: &str) -> Result<BTreeMap<u64, Json>, Error> {
    let json: Json = serde_json::from_str(text)
        .map_err(|e| Error::new(format!("the openings are not JSON: {e}")))?;
    let given = json["openings"].as_array().map_or(0, Vec::len);
    if given > open::MAX_OPEN {
        return Err(Error::new(format!(
            "the file opens {given} rows, more than the {} an audit opens",
            open::MAX_OPEN
        )));
    }
    let mut map = BTreeMap::new();
    for entry in json["openings"].as_array().into_iter().flatten() {
        if let Some(index) = entry["index"].as_u64()
            && map.insert(index, entry.clone()).is_some()
        {
            // Which of two openings of one leaf counts must not depend on their order.
            return Err(Error::new(format!("leaf {index} is opened twice")));
        }
    }
    Ok(map)
}

/// The path of the evidence population `key`, as the file's `evidence` names it.
fn evidence_path<'a>(body: &'a Json, key: &str) -> Option<&'a str> {
    body["evidence"]
        .as_array()?
        .iter()
        .find(|e| e["key"].as_str() == Some(key))
        .and_then(|e| e["proof"].as_str())
}

/// The proofs the file names, each parsed once.
struct Proofs {
    parsed: HashMap<String, Result<Json, String>>,
}

impl Proofs {
    fn of(files: &Map<String, Json>) -> Proofs {
        let parsed = files
            .iter()
            .filter(|(path, _)| path.ends_with(".kproof"))
            .map(|(path, text)| {
                let json = text
                    .as_str()
                    .ok_or_else(|| format!("the file {path} is not text"))
                    .and_then(|t| {
                        serde_json::from_str(t)
                            .map_err(|e| format!("the file {path} is not JSON: {e}"))
                    });
                (path.clone(), json)
            })
            .collect();
        Proofs { parsed }
    }

    fn get(&self, path: &str) -> Result<&Json, Error> {
        match self.parsed.get(path) {
            Some(Ok(json)) => Ok(json),
            Some(Err(why)) => Err(Error::new(why.clone())),
            None => Err(Error::new(format!("the file {path} was not given"))),
        }
    }
}

/// The journal's opened rows by entry and line, and what is wrong with them: a row that does not
/// open under the journal's root, or two rows that share an entry and line and so cannot be told
/// apart.
struct Journal {
    rows: BTreeMap<(String, String), Json>,
    known: BTreeSet<(String, String)>,
}

impl Journal {
    /// Whether a sampled row is a known misstatement: the journal tests flag this very row, the
    /// same entry and line opened from the journal's commitment with the same values.
    /// The sampled line's book value must also be the flagged line's amount, so a row counted as
    /// known adds to the known misstatement exactly what the sample leaves out.
    fn is_known(&self, key: &(String, String), row: &Json, book: &str, amount: &str) -> bool {
        self.known.contains(key)
            && self.rows.get(key).is_some_and(|flagged| {
                same(flagged, row) && number(&flagged[amount]).map(plain).as_deref() == Some(book)
            })
    }
}

fn journal_rows(
    body: &Json,
    files: &Map<String, Json>,
    problems: &mut Vec<String>,
) -> Result<BTreeMap<(String, String), Json>, Error> {
    let journal = &body["journal"];
    let proof = open::proof(file(files, journal["proof"].as_str().unwrap_or(""))?)?;
    let openings = openings_by_index(file(files, journal["openings"].as_str().unwrap_or(""))?)?;
    let columns = &journal["config"]["columns"];
    let col = |k: &str| columns[k].as_str().unwrap_or(k).to_string();
    let mut rows: BTreeMap<(String, String), Json> = BTreeMap::new();
    for (index, opening) in &openings {
        match open::checked(&proof, opening, None) {
            // A leaf's first row is its journal line, as the tests read it; the rows after it
            // are what the line was joined to.
            Ok((found, _)) => {
                let Some(row) = found.into_iter().next() else {
                    problems.push(format!("leaf {index}: it holds no row"));
                    continue;
                };
                let key = (
                    text(&row[col("entry")]).unwrap_or_default(),
                    text(&row[col("line")]).unwrap_or_default(),
                );
                if rows.contains_key(&key) {
                    problems.push(format!(
                        "entry {} line {} is opened twice, so its lines cannot be told apart",
                        key.0, key.1
                    ));
                    continue;
                }
                rows.insert(key, row);
            }
            Err(error) => problems.push(format!("leaf {index}: {}", error.0)),
        }
    }
    Ok(rows)
}

fn journal_checks(
    body: &Json,
    files: &Map<String, Json>,
    checks: &mut Checks,
) -> Result<Journal, Error> {
    let journal = &body["journal"];
    let named = journal["proof"].as_str().unwrap_or("");
    if evidence_path(body, "journal") != Some(named) {
        checks.add(
            "journal tests",
            false,
            format!("the journal's proof {named} is not the journal's proof in the evidence"),
        );
        return Ok(Journal {
            rows: BTreeMap::new(),
            known: BTreeSet::new(),
        });
    }
    let mut problems = Vec::new();
    let tested_to = journal["config"]["period_end"].as_str().unwrap_or("");
    let audited_to = body["period_end"].as_str().unwrap_or("");
    if tested_to != audited_to {
        problems.push(format!(
            "the journal tests' period end {tested_to} is not the audit's {audited_to}"
        ));
    }
    let rows = journal_rows(body, files, &mut problems)?;
    let mut by_entry: HashMap<&str, Vec<&Json>> = HashMap::new();
    for ((entry, _), row) in &rows {
        by_entry.entry(entry.as_str()).or_default().push(row);
    }
    let config = &journal["config"];
    let columns = &config["columns"];
    let col = |k: &str| columns[k].as_str().unwrap_or(k).to_string();
    let mut checked = 0usize;
    let mut known = 0.0f64;
    let mut counted = BTreeSet::new();
    let revenue: HashSet<String> = config["revenue_accounts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Json::as_str)
        .map(str::to_lowercase)
        .collect();
    let mut seen = HashSet::new();
    for test in journal["result"]["tests"].as_array().into_iter().flatten() {
        let name = test["name"].as_str().unwrap_or("");
        if !journal::TESTS.contains(&name) {
            problems.push(format!("no journal test is named {name}"));
            continue;
        }
        if !seen.insert(name) {
            problems.push(format!("the journal test {name} appears twice"));
            continue;
        }
        let enabled = config[name]["enabled"].as_bool().unwrap_or(true);
        if test["kind"] != config[name]["kind"] || test["enabled"].as_bool() != Some(enabled) {
            problems.push(format!(
                "{name}: its kind or whether it ran is not what the configuration states"
            ));
        }
        let flagged = test["flagged"].as_array().map_or(&[][..], Vec::as_slice);
        if test["count"].as_u64() != Some(flagged.len() as u64) {
            problems.push(format!(
                "{name}: a count of {} for {} flagged line(s)",
                test["count"],
                flagged.len()
            ));
        }
        if !enabled && !flagged.is_empty() {
            problems.push(format!("{name}: turned off, but it flags lines"));
        }
        let mut amount_on_revenue = 0.0;
        for item in flagged {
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
                let original = by_entry
                    .get(earlier)
                    .into_iter()
                    .flatten()
                    .any(|r| journal::recheck_pair(row, r, config).is_ok());
                if !original {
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
    let listed: BTreeSet<(String, String)> = journal["result"]["known_lines"]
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
    if listed != counted {
        problems.push(
            "the known lines are not the misstatements the journal tests flag on revenue"
                .to_string(),
        );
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
    Ok(Journal {
        rows,
        known: counted,
    })
}

fn sample_checks(
    body: &Json,
    files: &Map<String, Json>,
    proofs: &Proofs,
    journal: Option<&Journal>,
    seed: Option<&[u8]>,
    checks: &mut Checks,
) -> Result<(), Error> {
    let sampling = &body["sampling"];
    let path = sampling["proof"].as_str().unwrap_or("");
    // The sample is of the revenue line's own proof, vouched to the customer master's own proof.
    let mut bound = Vec::new();
    if sampling["line"].as_str() != Some("revenue") {
        bound.push(format!(
            "the sample is of revenue, not {}",
            sampling["line"].as_str().unwrap_or("an unnamed line")
        ));
    }
    let revenue = line_by_key(body, "revenue")
        .filter(|l| l["status"].as_str() == Some("proved"))
        .and_then(|l| l["proof"].as_str());
    if revenue != Some(path) {
        bound.push(format!(
            "the sample's proof {path} is not the revenue line's proof"
        ));
    }
    let customers = sampling["evidence"]["proof"].as_str().unwrap_or("");
    if evidence_path(body, "customer_master") != Some(customers) {
        bound.push(format!(
            "the sample is vouched to {customers}, not the customer master's proof in the evidence"
        ));
    }
    if !bound.is_empty() {
        checks.add("sample", false, bound.join("; "));
        return Ok(());
    }
    checks.add(
        "sample",
        true,
        "the sample is of the revenue line's proof, vouched to the customer master's",
    );
    let proof_text = file(files, path)?;
    let proof = proofs.get(path)?;
    let confidence = body["confidence"].as_f64().unwrap_or(0.95);
    let plan = mus::plan(
        population(proof),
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
    let stated_seed = sampling["auditor_seed"].as_str().unwrap_or("");
    let extra = unhex(stated_seed).unwrap_or_default();
    let request = mus::request(proof_text, size, &extra)?;
    let drawn = same(&request, &sampling["request"]);
    checks.add(
        "sample draw",
        drawn,
        if drawn {
            "the points are reproduced from the commitment's root and the file's seed".to_string()
        } else {
            "the sample request is not the one the commitment's root and seed give: the seed or the \
             points were changed"
                .to_string()
        },
    );
    match seed {
        Some(held) if held == extra.as_slice() => {
            checks.add("seed", true, "the draw used the seed you hold");
        }
        Some(_) => {
            checks.add(
                "seed",
                false,
                format!(
                    "the file's seed '{stated_seed}' is not the seed you hold: the draw is not the one \
                     you fixed"
                ),
            );
        }
        None => checks.skip(
            "seed",
            "the draw is reproduced from the file's own seed; give --seed to check the seed you hold",
        ),
    }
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
    let customer_proof = open::proof(file(files, customers)?)?;
    let customer_openings = evidence["openings"]
        .as_str()
        .map(|p| file(files, p).and_then(openings_by_index))
        .transpose()?
        .unwrap_or_default();
    let read = read_proof(proof_text)?;
    let mut problems = Vec::new();
    let items = sampling["items"].as_array().cloned().unwrap_or_default();
    // One item for each slot of the request, each once: an item repeated in another's place would
    // drop the other from the evaluation.
    let mut slots: Vec<u64> = items
        .iter()
        .map(|i| i["slot"].as_u64().unwrap_or(u64::MAX))
        .collect();
    slots.sort_unstable();
    if !slots.iter().copied().eq(0..size) {
        problems.push(format!(
            "the items must cover each slot from 0 to {} once",
            size.saturating_sub(1)
        ));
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
        // Known only when the journal tests flag this very row: the same entry and line, opened
        // from the journal's commitment with the same values.
        let key = (entry, line);
        let is_known = journal.is_some_and(|j| {
            j.is_known(
                &key,
                &row,
                item["book"].as_str().unwrap_or(""),
                &col("amount"),
            )
        });
        if item["known"].as_bool().unwrap_or(false) != is_known {
            problems.push(format!(
                "{label}: counted as known where the journal tests do not flag this row, or the reverse"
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
                    .and_then(|opening| open::checked(&customer_proof, opening, None).ok())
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
    let evaluation = mus::evaluate(&items_of(sampling), population(proof), size, confidence)?;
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

/// The checks that need nothing but the file: its structure, its id and its signature. A reader
/// stops here, before reading any file it names, when one fails.
fn identity_checks(
    text: &str,
    expected: Option<&str>,
    allow_unsigned: bool,
) -> (Checks, Option<Json>) {
    let mut checks = Checks { list: Vec::new() };
    if text.len() > MAX_FILE {
        checks.add(
            "structure",
            false,
            "the file is larger than an audit file may be",
        );
        return (checks, None);
    }
    let body: Json = match serde_json::from_str(text) {
        Ok(body @ Json::Object(_)) => body,
        _ => {
            checks.add("structure", false, "the file is not a JSON object");
            return (checks, None);
        }
    };
    let version = body["format_version"].as_u64().unwrap_or(0);
    if body["format"] != FORMAT || !(1..=FORMAT_VERSION).contains(&version) {
        checks.add(
            "structure",
            false,
            format!("this is not an audit file this Konstruct reads (format {FORMAT}, versions 1 to {FORMAT_VERSION})"),
        );
        return (checks, Some(body));
    }
    let confidence = body["confidence"].as_f64().unwrap_or(f64::NAN);
    let materiality = number(&body["materiality"]).unwrap_or(f64::NAN);
    if !(0.5..1.0).contains(&confidence) {
        checks.add(
            "structure",
            false,
            format!(
                "the sample's confidence is {}: an audit needs a confidence of at least 0.5 and below 1",
                body["confidence"]
            ),
        );
    } else if materiality.is_nan() || materiality <= 0.0 {
        checks.add(
            "structure",
            false,
            "the materiality is not an amount above 0",
        );
    } else {
        checks.add("structure", true, format!("{FORMAT}, version {version}"));
    }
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
    (checks, Some(body))
}

/// The structure, id and signature of an audit file alone, as [`verify`] reports them: what a
/// reader checks before reading any file the audit names.
pub fn identity(text: &str, expected: Option<&str>, allow_unsigned: bool) -> Json {
    let (checks, body) = identity_checks(text, expected, allow_unsigned);
    finish(checks, body.as_ref(), expected.is_some())
}

fn proof_problems<'a>(
    body: &'a Json,
    proofs: &Proofs,
    audits: &Map<String, Json>,
) -> (usize, Vec<String>) {
    let mut problems = Vec::new();
    let mut proved = 0;
    let audit_failure = |path: &str| -> Option<String> {
        let audit = audits.get(path);
        if audit.and_then(|a| a["ok"].as_bool()).unwrap_or(false) {
            return None;
        }
        Some(
            audit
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
                .unwrap_or_else(|| "it was not audited".into()),
        )
    };
    let signer = &body["signature"]["public_key"];
    let lines: Vec<&Json> = body["lines"].as_array().into_iter().flatten().collect();
    let mut keys = HashSet::new();
    for line in &lines {
        let key = line["key"].as_str().unwrap_or("");
        if !keys.insert(key) {
            problems.push(format!("the line {key} appears twice"));
        }
    }
    let asked: Vec<&str> = body["request"]["lines"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Json::as_str)
        .collect();
    for key in &asked {
        if !keys.contains(key) {
            problems.push(format!("{key} was asked for and is not in the audit"));
        }
    }
    if body["request"]["source"].as_str() == Some(STANDARD_REQUEST) {
        let standard: Vec<String> = super::lines::catalogue()
            .iter()
            .filter_map(|l| l["key"].as_str().map(str::to_string))
            .collect();
        if asked.iter().map(|k| k.to_string()).collect::<Vec<_>>() != standard {
            problems.push(format!(
                "the standard request names {}, not {}",
                standard.join(", "),
                asked.join(", ")
            ));
        }
    }
    // Each proof stands for one line or evidence population: two that share one would prove the
    // same rows twice and leave a line unproved behind another's figure.
    let mut owners: HashMap<&str, String> = HashMap::new();
    let mut owned = |path: &'a str, owner: String, problems: &mut Vec<String>| {
        if let Some(earlier) = owners.get(path) {
            problems.push(format!("{owner} and {earlier} name the same proof {path}"));
        } else {
            owners.insert(path, owner);
        }
    };
    for line in &lines {
        let title = line["title"].as_str().unwrap_or("");
        let proved_status = line["status"].as_str() == Some("proved");
        let Some(path) = line["proof"].as_str() else {
            if proved_status {
                problems.push(format!("{title}: proved, but no proof is named"));
            }
            continue;
        };
        owned(path, title.to_string(), &mut problems);
        if !proved_status {
            continue;
        }
        match proofs.get(path) {
            Ok(proof) => {
                if !same(&facts(proof), &line["figure"]) {
                    problems.push(format!("{title}: the figure is not what its proof states"));
                } else if let Some(why) = audit_failure(path) {
                    problems.push(format!("{title}: its proof fails its audit: {why}"));
                } else if signer.is_string() && proof["signature"]["public_key"] != *signer {
                    problems.push(format!("{title}: its proof is signed by another key"));
                } else {
                    proved += 1;
                }
            }
            Err(error) => problems.push(format!("{title}: {}", error.0)),
        }
    }
    let mut evidence = HashSet::new();
    for item in body["evidence"].as_array().into_iter().flatten() {
        let key = item["key"].as_str().unwrap_or("");
        if !matches!(key, "customer_master" | "journal") || !evidence.insert(key) {
            problems.push(format!("the evidence names {key} where it names the customer master and the journal once each"));
            continue;
        }
        let path = item["proof"].as_str().unwrap_or("");
        owned(path, format!("the {key}"), &mut problems);
        match proofs.get(path) {
            Ok(proof) => {
                if !same(&facts(proof), &item["figure"]) {
                    problems.push(format!("the {key}'s figure is not what its proof states"));
                } else if let Some(why) = audit_failure(path) {
                    problems.push(format!("the proof of the {key} fails its audit: {why}"));
                } else if signer.is_string() && proof["signature"]["public_key"] != *signer {
                    problems.push(format!("the proof of the {key} is signed by another key"));
                } else {
                    proved += 1;
                }
            }
            Err(error) => problems.push(format!("the {key}: {}", error.0)),
        }
    }
    (proved, problems)
}

/// What the run writes as a request's source when no request was given.
pub const STANDARD_REQUEST: &str = "the standard statement lines";

fn reconciliation_checks(body: &Json, files: &Map<String, Json>, checks: &mut Checks) {
    let mut problems = Vec::new();
    let mut recs = 0;
    let mut lines = HashSet::new();
    for rec in body["reconciliations"].as_array().into_iter().flatten() {
        recs += 1;
        let name = rec["name"].as_str().unwrap_or("");
        let Some(line) = rec["line"]
            .as_str()
            .filter(|l| matches!(*l, "cash_receipts" | "receivables"))
        else {
            problems.push(format!(
                "{name} names no statement line it reconciles (cash_receipts or receivables)"
            ));
            continue;
        };
        if !lines.insert(line) {
            problems.push(format!("{line} is reconciled twice"));
        }
        // A total that is stated must be a number: one that is not would read as no total, and
        // drop what the counterparty holds from the difference.
        if !rec["counterparty_total"].is_null() && number(&rec["counterparty_total"]).is_none() {
            problems.push(format!(
                "{name} states a counterparty total that is not a number: {}",
                rec["counterparty_total"]
            ));
        }
        let Some(stated) = rec["ledger_total"].as_str() else {
            problems.push(format!("{name} states no ledger total"));
            continue;
        };
        let proven = line_by_key(body, line)
            .filter(|l| l["status"].as_str() == Some("proved"))
            .and_then(|l| number(&l["figure"]["value"]))
            .map(plain);
        match proven {
            None => problems.push(format!("{name}: its line {line} is not proved")),
            Some(p) if p != stated => problems.push(format!(
                "{name}: the ledger's total is not its line's proven figure"
            )),
            Some(_) => {}
        }
        match rec["receipt"].as_str().map(|p| file(files, p)) {
            Some(Ok(receipt))
                if Some(file_digest(receipt).as_str()) == rec["receipt_digest"].as_str() => {}
            Some(Ok(_)) => problems.push(format!(
                "{name}: the receipt is not the one the file records"
            )),
            Some(Err(error)) => problems.push(format!("{name}: {}", error.0)),
            None => problems.push(format!("{name}: no receipt is named")),
        }
        if !same(&reconcile(rec), &rec["result"]) {
            problems.push(format!(
                "{name}: the unreconciled difference is not what its totals give ({})",
                money(amount(&reconcile(rec)["unreconciled"]))
            ));
        }
    }
    if recs == 0 {
        checks.skip("reconciliations", "no reconciliation was made");
    } else {
        let ok = problems.is_empty();
        checks.add(
            "reconciliations",
            ok,
            if ok {
                format!(
                    "{recs} reconciliation(s): each ledger total is a proven figure, each receipt is \
                     the one recorded and each difference is what the totals give"
                )
            } else {
                problems.join("; ")
            },
        );
    }
}

/// The third party's report on an audit file, as JSON: its text, each file it names (`{path:
/// text}`), each proof's audit report by its path, the key it must be signed by, the seed the
/// reader holds for the draw, and whether an unsigned file is checked at all.
pub fn verify(
    text: &str,
    files: &Map<String, Json>,
    audits: &Map<String, Json>,
    expected: Option<&str>,
    seed: Option<&[u8]>,
    allow_unsigned: bool,
) -> Json {
    let (mut checks, body) = identity_checks(text, expected, allow_unsigned);
    let Some(body) = body.filter(|_| checks.list.first().is_some_and(|c| c["status"] == "pass"))
    else {
        return finish(checks, None, expected.is_some());
    };
    // A file whose id or signature fails is refused before anything it names is parsed.
    if checks.list.iter().any(|c| c["status"] == "fail") {
        return finish(checks, Some(&body), expected.is_some());
    }
    let proofs = Proofs::of(files);
    let (proved, problems) = proof_problems(&body, &proofs, audits);
    let ok = problems.is_empty();
    checks.add(
        "proofs",
        ok,
        if ok {
            format!("{proved} proof(s) hold, and each figure is the one its proof proves")
        } else {
            problems.into_iter().take(12).collect::<Vec<_>>().join("; ")
        },
    );
    let journal = if body["journal"]["result"].is_object() {
        match journal_checks(&body, files, &mut checks) {
            Ok(journal) => Some(journal),
            Err(error) => {
                checks.add("journal tests", false, error.0);
                None
            }
        }
    } else {
        checks.skip("journal tests", "the journal entry tests were not run");
        None
    };
    if body["sampling"].is_object() {
        if let Err(error) =
            sample_checks(&body, files, &proofs, journal.as_ref(), seed, &mut checks)
        {
            checks.add("sample", false, error.0);
        }
    } else {
        checks.skip("sample", "no sample was drawn");
    }
    reconciliation_checks(&body, files, &mut checks);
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
    finish(checks, Some(&body), expected.is_some())
}

/// The report: whether every check holds and, when they do, whether the file is pinned to the
/// auditor (signed, and by the key the reader gave), without which a self-consistent file proves
/// only that its computations agree with each other.
fn finish(checks: Checks, body: Option<&Json>, pinned: bool) -> Json {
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
    let signed = body.is_some_and(|b| b["signature"].is_object());
    let complete = ok && signed && pinned;
    let stated = opinion.as_str().unwrap_or("the file states no opinion");
    let headline = if !ok {
        format!(
            "The audit file does not hold: {} failed.",
            failed.join(", ")
        )
    } else if complete {
        format!("Every conclusion holds: {stated}")
    } else {
        let why = if signed {
            "no --public-key was given, so anyone with a key could have made and signed a \
             self-consistent file"
        } else {
            "it is not signed"
        };
        format!("The computations hold, but nothing pins who made the file: {why}. {stated}")
    };
    json!({
        "ok": ok,
        "complete": complete,
        "headline": headline,
        "opinion": opinion,
        "id": body.map(|b| b["id"].clone()),
        "signed": signed,
        "public_key": body.map(|b| b["signature"]["public_key"].clone()),
        "checks": checks.list,
        "failed": failed,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn openings(indexes: impl IntoIterator<Item = u64>) -> String {
        let list: Vec<Json> = indexes.into_iter().map(|i| json!({"index": i})).collect();
        json!({ "openings": list }).to_string()
    }

    #[test]
    fn a_sampled_row_is_known_only_at_the_amount_the_journal_flagged() {
        let key = ("E1".to_string(), "1".to_string());
        let row = json!({"entry_id": "E1", "line_no": 1, "amount": {"t": "dec", "v": "500.00"}});
        let journal = Journal {
            rows: BTreeMap::from([(key.clone(), row.clone())]),
            known: BTreeSet::from([key.clone()]),
        };
        assert!(journal.is_known(&key, &row, "500.00", "amount"));
        assert!(!journal.is_known(&key, &row, "900.00", "amount"));
    }

    #[test]
    fn a_journal_leaf_is_keyed_by_its_first_row_as_the_tests_read_it() {
        use crate::proof::commit::commit;
        let body = crate::assure::open::tests::body().replace(r#""value":60"#, r#""value":30"#);
        let leaves = json!([
            {"rows": [{"relation": "raw.t", "values": {"id": "a", "line": 1, "amount": 10}},
                      {"relation": "raw.u", "values": {"note": "x"}}], "shares": [10]},
            {"rows": [{"relation": "raw.t", "values": {"id": "b", "line": 1, "amount": 20}},
                      {"relation": "raw.u", "values": {"note": "y"}}], "shares": [20]}
        ])
        .to_string();
        let (text, data) = commit(&body, leaves.as_bytes(), None, &[9u8; 32]).unwrap();
        let wanted: HashSet<String> = ["a".to_string(), "b".to_string()].into();
        let (openings, _) = open::open_where(&data, "id", &wanted).unwrap();
        let mut files = Map::new();
        files.insert("p".into(), json!(text));
        files.insert(
            "o".into(),
            json!(json!({ "openings": openings }).to_string()),
        );
        let audit = json!({"journal": {"proof": "p", "openings": "o",
            "config": {"columns": {"entry": "id", "line": "line"}}}});
        let mut problems = Vec::new();
        let rows = journal_rows(&audit, &files, &mut problems).unwrap();
        assert!(problems.is_empty(), "{problems:?}");
        assert_eq!(rows.len(), 2);
    }

    #[test]
    fn openings_are_capped_and_a_leaf_opened_twice_is_refused() {
        assert_eq!(openings_by_index(&openings([3, 1])).unwrap().len(), 2);
        let twice = openings_by_index(&openings([1, 2, 1])).unwrap_err();
        assert_eq!(twice.0, "leaf 1 is opened twice");
        let many = openings_by_index(&openings(0..=open::MAX_OPEN as u64)).unwrap_err();
        assert!(
            many.0.contains("more than the 100000 an audit opens"),
            "{}",
            many.0
        );
    }

    #[test]
    fn a_confidence_outside_one_half_to_one_is_refused_before_the_signature() {
        for confidence in [0.3, 1.0, f64::NAN] {
            let body = json!({"format": FORMAT, "format_version": FORMAT_VERSION,
                "confidence": confidence, "materiality": "100.00", "lines": [],
                "reconciliations": []});
            let (checks, _) = identity_checks(&body.to_string(), None, true);
            let structure = &checks.list[0];
            assert_eq!(structure["status"], "fail", "{confidence}: {structure}");
        }
    }
}

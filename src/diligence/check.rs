//! The counterparty's check of a pack: its id and signature, each figure against its proof, each
//! proof's own audit (done by `crate::proof::audit` and given here), and the deviations run again
//! from the proofs' formulas against this Konstruct's own standard definitions. The verdict of a
//! KPI is `verified`, `verified_with_deviation`, `failed` or `missing`.

use serde_json::{Map, Value as Json, json};

use super::catalogue::catalogue;
use super::deviation::deviations;
use super::pack::id_of;
use super::{FORMAT, FORMAT_VERSION, PACK_MAX, SIGNING_DOMAIN};
use crate::proof::sign::verify_in;
use crate::proof::tree::{hex, unhex};

fn check(name: &str, status: &str, message: impl Into<String>) -> Json {
    json!({"name": name, "status": status, "message": message.into()})
}

fn signature_check(pack: &Json, id: &[u8], expected: Option<&str>, allow_unsigned: bool) -> Json {
    let signer = pack["signature"]["public_key"].as_str();
    let Some((public, signature)) = signer.zip(pack["signature"]["signature"].as_str()) else {
        if allow_unsigned && expected.is_none() {
            return check(
                "signature",
                "skip",
                "the pack is not signed: anyone could have made it; trust it only through an id \
                 published where you trust it",
            );
        }
        return check(
            "signature",
            "fail",
            "the pack is not signed, so nothing shows who made it; --allow-unsigned checks it \
             anyway",
        );
    };
    let verified = match (unhex(public), unhex(signature)) {
        (Some(p), Some(s)) => verify_in(SIGNING_DOMAIN, &p, id, &s).is_ok(),
        _ => false,
    };
    if !verified {
        check("signature", "fail", "the signature does not match the pack")
    } else if expected.is_some_and(|e| !e.eq_ignore_ascii_case(public)) {
        check(
            "signature",
            "fail",
            "the pack is signed, but not by the key you gave",
        )
    } else {
        let short: String = public.chars().take(16).collect();
        check("signature", "pass", format!("signed by the key {short}"))
    }
}

/// The checks of the pack itself, and the pack when it can be read.
fn pack_checks(
    text: &str,
    expected: Option<&str>,
    allow_unsigned: bool,
) -> (Vec<Json>, Option<Json>) {
    let mut checks = Vec::new();
    if text.len() > PACK_MAX {
        checks.push(check(
            "structure",
            "fail",
            format!("the pack is larger than {} MiB", PACK_MAX >> 20),
        ));
        return (checks, None);
    }
    let pack: Json = match serde_json::from_str(text) {
        Ok(pack @ Json::Object(_)) => pack,
        _ => {
            checks.push(check("structure", "fail", "pack.json is not a JSON object"));
            return (checks, None);
        }
    };
    let version = pack["format_version"].as_u64();
    if pack["format"] != FORMAT
        || version.is_none_or(|v| v == 0 || v > FORMAT_VERSION)
        || !pack["kpis"].is_array()
    {
        checks.push(check(
            "structure",
            "fail",
            format!(
                "pack.json is not a diligence pack of a format version (1 to {FORMAT_VERSION}) \
                 this Konstruct reads"
            ),
        ));
        return (checks, None);
    }
    checks.push(check(
        "structure",
        "pass",
        format!("a diligence pack, format version {}", version.unwrap_or(1)),
    ));
    let id = id_of(&pack);
    if pack["id"].as_str() == Some(hex(&id).as_str()) {
        checks.push(check("id", "pass", "the contents hash to the pack's id"));
    } else {
        checks.push(check(
            "id",
            "fail",
            "the pack was changed after it was made: its contents do not hash to its id",
        ));
    }
    checks.push(signature_check(&pack, &id, expected, allow_unsigned));
    (checks, Some(pack))
}

fn failed_checks(audit: &Json) -> Vec<String> {
    let mut found = Vec::new();
    for list in [&audit["checks"], &audit["openings"]["checks"]] {
        for item in list.as_array().into_iter().flatten() {
            if item["status"] == "fail" {
                found.push(format!(
                    "{}: {}",
                    item["name"].as_str().unwrap_or("check"),
                    item["message"].as_str().unwrap_or_default()
                ));
            }
        }
    }
    found
}

/// The KPI as this Konstruct's catalogue states it, so that the deviations are run against the
/// standard the counterparty holds, not the one the pack carries.
fn standard_of(kpi: &Json) -> Json {
    catalogue()
        .as_array()
        .into_iter()
        .flatten()
        .find(|k| k["key"] == kpi["key"])
        .cloned()
        .unwrap_or_else(|| kpi.clone())
}

fn statuses(found: &Json) -> Vec<(String, String)> {
    found["scenarios"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|s| {
            (
                s["id"].as_str().unwrap_or_default().to_owned(),
                s["status"].as_str().unwrap_or_default().to_owned(),
            )
        })
        .collect()
}

/// What is wrong with one figure: its proof against the pack, the signer and its audit.
fn figure_problems(
    figure: &Json,
    proof: Option<&Json>,
    stated_digest: Option<&str>,
    signer: Option<&str>,
    audits: &Map<String, Json>,
) -> Vec<String> {
    let period = figure["period"].as_str().unwrap_or("?");
    let path = figure["proof"].as_str().unwrap_or_default();
    let Some(proof) = proof else {
        return vec![format!("the proof {path} is not in the pack")];
    };
    let mut wrong = Vec::new();
    if proof["id"] != figure["id"] {
        wrong.push(format!(
            "the proof {path} is not the one the pack lists: its id differs, so it was changed or \
             replaced"
        ));
    }
    if proof["result"]["text"] != figure["value"] {
        wrong.push(format!(
            "the pack states {} for {period}, but the proof proves {}",
            figure["value"].as_str().unwrap_or("?"),
            proof["result"]["text"].as_str().unwrap_or("?")
        ));
    }
    if proof["formula"]["digest"].as_str() != stated_digest {
        wrong.push(format!(
            "the definition changed: the formula the proof of {period} states is not the one the \
             pack states"
        ));
    }
    if let Some(signer) = signer
        && proof["signature"]["public_key"].as_str() != Some(signer)
    {
        wrong.push(format!(
            "the proof of {period} is not signed by the pack's key"
        ));
    }
    match audits.get(path) {
        None => wrong.push(format!("the proof of {period} was not audited")),
        Some(audit) if audit["ok"] != true => {
            let failures = failed_checks(audit);
            if failures.is_empty() {
                wrong.push(format!("the proof of {period} fails its audit"));
            }
            for failure in failures {
                wrong.push(format!("the proof of {period} fails its audit: {failure}"));
            }
        }
        Some(_) => {}
    }
    wrong
}

/// One KPI's verdict: its figures against their proofs and audits, and its deviations again.
fn kpi_verdict(
    kpi: &Json,
    signer: Option<&str>,
    proofs: &Map<String, Json>,
    audits: &Map<String, Json>,
) -> Json {
    let key = kpi["key"].as_str().unwrap_or_default();
    let title = kpi["title"].as_str().unwrap_or(key);
    let mut out =
        json!({"key": key, "title": title, "problems": [], "figures": [], "gaps": kpi["gaps"]});
    if kpi["status"] != "mapped" {
        out["verdict"] = json!("missing");
        out["reason"] = kpi["reason"].clone();
        return out;
    }
    let mut problems: Vec<String> = Vec::new();
    let mut figures = Vec::new();
    let mut first: Option<Json> = None;
    let stated_digest = kpi["definition"]["digest"].as_str();
    for figure in kpi["figures"].as_array().into_iter().flatten() {
        let path = figure["proof"].as_str().unwrap_or_default();
        let proof = proofs
            .get(path)
            .and_then(Json::as_str)
            .and_then(|t| serde_json::from_str::<Json>(t).ok());
        let wrong = figure_problems(figure, proof.as_ref(), stated_digest, signer, audits);
        let mut shown = json!({
            "period": figure["period"],
            "value": figure["value"],
            "proof": path,
            "status": if wrong.is_empty() { "pass" } else { "fail" },
        });
        if !wrong.is_empty() {
            shown["problems"] = json!(wrong);
            problems.extend(wrong);
        }
        if let Some(proof) = proof {
            first.get_or_insert(proof);
        }
        figures.push(shown);
    }
    if figures.is_empty() {
        problems.push("the pack maps the KPI but holds no figure of it".into());
    }
    if let Some(proof) = &first {
        let again = deviations(&standard_of(kpi), &kpi["binding"], proof);
        if statuses(&again) != statuses(&kpi["deviations"]) {
            problems.push(
                "the deviations the pack states are not those its proofs give against the \
                 standard definition"
                    .into(),
            );
        }
        out["deviations"] = again;
    }
    let differs = out["deviations"]["differs"].as_u64().unwrap_or(0);
    out["verdict"] = json!(if !problems.is_empty() {
        "failed"
    } else if differs > 0 {
        "verified_with_deviation"
    } else {
        "verified"
    });
    out["problems"] = json!(problems);
    out["figures"] = json!(figures);
    out
}

fn listed(items: &[String]) -> String {
    match items {
        [] => String::new(),
        [one] => one.clone(),
        [rest @ .., last] => format!("{} and {last}", rest.join(", ")),
    }
}

fn proved(verdict: &Json) -> bool {
    verdict["verdict"]
        .as_str()
        .is_some_and(|v| v.starts_with("verified"))
}

fn headline(checks: &[Json], kpis: &[Json]) -> String {
    let failures: Vec<&str> = checks
        .iter()
        .filter(|c| c["status"] == "fail")
        .filter_map(|c| c["message"].as_str())
        .collect();
    if !failures.is_empty() {
        return format!(
            "The pack fails its own checks ({}), so none of its KPIs can be relied on.",
            failures.join("; ")
        );
    }
    let total = kpis.len();
    let good = kpis.iter().filter(|k| proved(k)).count();
    let deviating = kpis
        .iter()
        .filter(|k| k["verdict"] == "verified_with_deviation")
        .count();
    let mut line = if good == total {
        format!("All {total} requested KPIs are proved")
    } else {
        format!("{good} of {total} requested KPIs are proved")
    };
    if deviating > 0 {
        line +=
            &format!(", {deviating} of them by a definition that departs from the standard one");
    }
    line.push('.');
    let not: Vec<String> = kpis
        .iter()
        .filter(|k| !proved(k))
        .map(|k| {
            format!(
                "{} ({})",
                k["title"].as_str().unwrap_or_default(),
                k["verdict"].as_str().unwrap_or_default()
            )
        })
        .collect();
    if !not.is_empty() {
        line += &format!(" Not proved: {}.", listed(&not));
    }
    line
}

/// The counterparty's report on a pack: `ok`, the `headline` a board member reads first, the
/// checks of the pack and a verdict per KPI. `proofs` holds each proof's text by its path in the
/// pack (a proof not found is absent), `audits` each proof's audit report.
pub fn verify(
    text: &str,
    proofs: &Map<String, Json>,
    audits: &Map<String, Json>,
    expected: Option<&str>,
    allow_unsigned: bool,
) -> Json {
    let (checks, pack) = pack_checks(text, expected, allow_unsigned);
    let Some(pack) = pack else {
        let reason = checks
            .last()
            .and_then(|c| c["message"].as_str())
            .unwrap_or_default();
        return json!({
            "ok": false,
            "headline": format!("The pack cannot be read: {reason}."),
            "checks": checks,
            "kpis": [],
        });
    };
    let signer = pack["signature"]["public_key"].as_str();
    let kpis: Vec<Json> = pack["kpis"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|k| kpi_verdict(k, signer, proofs, audits))
        .collect();
    let line = headline(&checks, &kpis);
    let pack_ok = !checks.iter().any(|c| c["status"] == "fail");
    json!({
        "ok": pack_ok && kpis.iter().all(proved),
        "headline": line,
        "id": pack["id"],
        "signed": signer.is_some(),
        "public_key": signer,
        "as_of": pack["as_of"],
        "periods": pack["periods"],
        "checks": checks,
        "kpis": kpis,
        "proved": kpis.iter().filter(|k| proved(k)).count(),
        "requested": kpis.len(),
        "deviating": kpis.iter().filter(|k| k["verdict"] == "verified_with_deviation").count(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::diligence::pack::assemble;

    fn proof(id: &str) -> Json {
        json!({
            "id": id,
            "result": {"text": "12000"},
            "commitment": {"root": "r", "leaves": 1},
            "formula": {
                "digest": "blake2b-256:aa",
                "composed": "SUM(c.raw.lines.amount) * 12",
                "aggregates": [{"function": "SUM", "share": "c.raw.lines.amount", "sql": "SUM(amount)"}],
                "predicates": [],
                "result": "$0 * 12",
            },
            "lineage": {"sources": ["c.raw.lines.amount"], "joins": [], "grain": []},
            "signature": {"public_key": hex(&crate::proof::sign::sign(&[7u8; 32], b"x").unwrap().0)},
        })
    }

    fn manifest() -> Json {
        let mut arr = catalogue()[0].clone();
        arr["status"] = json!("mapped");
        arr["binding"] = json!({
            "amount": {"column": "c.raw.lines.amount"},
            "charge": {"column": "c.raw.lines.line_type", "values": {"recurring": "subscription", "one_off": "one_off"}},
        });
        arr["figures"] = json!([{"period": "2026-09-01", "proof": "proofs/arr.kproof"}]);
        let mut nrr = catalogue()[1].clone();
        nrr["status"] = json!("missing");
        nrr["reason"] = json!("no metric of the project is net revenue retention");
        json!({"as_of": "2026-09-30", "periods": "monthly", "kpis": [arr, nrr]})
    }

    fn texts(proofs: &[(&str, Json)]) -> Map<String, Json> {
        proofs
            .iter()
            .map(|(k, v)| ((*k).to_owned(), Json::String(v.to_string())))
            .collect()
    }

    #[test]
    fn a_signed_pack_verifies_and_every_change_to_it_fails() {
        let proofs = texts(&[("proofs/arr.kproof", proof("p1"))]);
        let seed = [7u8; 32];
        let text = assemble(&manifest(), &proofs, Some(&seed)).unwrap();
        let audits: Map<String, Json> = [(
            "proofs/arr.kproof".to_owned(),
            json!({"ok": true, "checks": []}),
        )]
        .into_iter()
        .collect();
        let report = verify(&text, &proofs, &audits, None, false);
        assert_eq!(
            report["kpis"][0]["verdict"], "verified_with_deviation",
            "{}",
            report["kpis"][0]
        );
        assert_eq!(report["kpis"][1]["verdict"], "missing");
        assert_eq!(
            report["headline"],
            "1 of 2 requested KPIs are proved, 1 of them by a definition that departs from the \
             standard one. Not proved: Net revenue retention (missing)."
        );
        // A figure changed in the pack breaks its id.
        let mut pack: Json = serde_json::from_str(&text).unwrap();
        pack["kpis"][0]["figures"][0]["value"] = json!("13000");
        let changed = verify(&pack.to_string(), &proofs, &audits, None, false);
        assert_eq!(changed["checks"][1]["status"], "fail");
        assert!(
            changed["headline"]
                .as_str()
                .unwrap()
                .starts_with("The pack fails")
        );
        // A proof replaced by another.
        let other = texts(&[("proofs/arr.kproof", proof("p2"))]);
        let replaced = verify(&text, &other, &audits, None, false);
        assert_eq!(replaced["kpis"][0]["verdict"], "failed");
        // Unsigned, and signed by another key than the one expected.
        let unsigned = assemble(&manifest(), &proofs, None).unwrap();
        assert_eq!(
            verify(&unsigned, &proofs, &audits, None, false)["ok"],
            false
        );
        assert_eq!(
            verify(&unsigned, &proofs, &audits, None, true)["checks"][2]["status"],
            "skip"
        );
        let wrong = verify(&text, &proofs, &audits, Some(&"00".repeat(32)), false);
        assert_eq!(wrong["checks"][2]["status"], "fail");
        assert_eq!(verify("[]", &proofs, &audits, None, false)["ok"], false);
    }
}

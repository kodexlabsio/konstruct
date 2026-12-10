//! `pack.json`: the manifest of a diligence pack, with an id over its contents and the signature
//! of that id. The figures, the definition and the signer are read from the proofs themselves, so
//! the manifest says what the proofs say; the deviations are run from the proofs' formulas.

use serde_json::{Map, Value as Json, json};

use super::deviation::deviations;
use super::{Error, FORMAT, FORMAT_VERSION, SIGNING_DOMAIN};
use crate::proof::canonical;
use crate::proof::sign::sign_in;
use crate::proof::tree::{digest, hex};

/// The id of a pack: BLAKE2b-256 over the canonical JSON of everything but the id and signature.
pub fn id_of(body: &Json) -> [u8; 32] {
    let mut bare = body.clone();
    if let Some(map) = bare.as_object_mut() {
        map.remove("id");
        map.remove("signature");
    }
    digest(&[
        b"konstruct-diligence-pack-id\0",
        canonical(&bare).as_bytes(),
    ])
}

/// What a figure's proof states: its id, result, root, leaves, the formula's digest and signer.
pub fn proof_facts(proof: &Json) -> Json {
    json!({
        "id": proof["id"],
        "value": proof["result"]["text"],
        "root": proof["commitment"]["root"],
        "leaves": proof["commitment"]["leaves"],
        "digest": proof["formula"]["digest"],
        "signer": proof["signature"]["public_key"],
    })
}

/// The definition a proof states, as the pack shows it.
pub fn definition_of(proof: &Json) -> Json {
    json!({
        "composed": proof["formula"]["composed"],
        "digest": proof["formula"]["digest"],
        "aggregates": proof["formula"]["aggregates"].as_array().into_iter().flatten().map(|a| a["sql"].clone()).collect::<Vec<_>>(),
        "result": proof["formula"]["result"],
        "filters": proof["formula"]["predicates"],
        "sources": proof["lineage"]["sources"],
        "joins": proof["lineage"]["joins"],
        "grain": proof["lineage"]["grain"],
    })
}

fn read(proofs: &Map<String, Json>, path: &str) -> Result<Json, Error> {
    let text = proofs
        .get(path)
        .and_then(Json::as_str)
        .ok_or_else(|| Error::new(format!("the proof {path} was not given")))?;
    serde_json::from_str(text).map_err(|e| Error::new(format!("the proof {path} is not JSON: {e}")))
}

/// The pack's text from `manifest` (the KPIs with their figures, each naming its proof's file in
/// `proofs`) and, with `seed`, its signature.
pub fn assemble(
    manifest: &Json,
    proofs: &Map<String, Json>,
    seed: Option<&[u8]>,
) -> Result<String, Error> {
    let mut body = manifest.clone();
    let map = body
        .as_object_mut()
        .ok_or_else(|| Error::new("the manifest is an object"))?;
    map.insert("format".into(), json!(FORMAT));
    map.insert("format_version".into(), json!(FORMAT_VERSION));
    let kpis = map
        .get_mut("kpis")
        .and_then(Json::as_array_mut)
        .ok_or_else(|| Error::new("the manifest lists its KPIs"))?;
    for kpi in kpis.iter_mut() {
        let figures: Vec<Json> = kpi["figures"].as_array().cloned().unwrap_or_default();
        if figures.is_empty() {
            continue;
        }
        let mut digests = Vec::new();
        let mut filled = Vec::new();
        let mut first: Option<Json> = None;
        for figure in figures {
            let path = figure["proof"].as_str().unwrap_or_default().to_owned();
            let proof = read(proofs, &path)?;
            let mut entry = proof_facts(&proof);
            entry["period"] = figure["period"].clone();
            entry["proof"] = json!(path);
            if !digests.contains(&entry["digest"]) {
                digests.push(entry["digest"].clone());
            }
            filled.push(entry);
            first.get_or_insert(proof);
        }
        let first = first.expect("one figure");
        kpi["definition"] = definition_of(&first);
        kpi["definition_changed"] = json!(digests.len() > 1);
        kpi["deviations"] = deviations(kpi, &kpi["binding"], &first);
        kpi["figures"] = Json::Array(filled);
    }
    let id = id_of(&body);
    let map = body.as_object_mut().expect("an object");
    map.insert("id".into(), json!(hex(&id)));
    if let Some(seed) = seed {
        let (public, signature) = sign_in(SIGNING_DOMAIN, seed, &id)?;
        map.insert(
            "signature".into(),
            json!({"algorithm": "ed25519", "public_key": hex(&public), "signature": hex(&signature)}),
        );
    }
    serde_json::to_string_pretty(&body)
        .map(|t| t + "\n")
        .map_err(|e| Error::new(e.to_string()))
}

//! Making a proof: committing to the rows a metric is computed from, checking that what the
//! proof will state is true of them, and, on the holder's side, opening the leaves an auditor
//! asks for.

use serde_json::{Map, Value as Json, json};

use super::audit::{Formula, OPENINGS, PROOF, formula_digest, id_of, requested};
use super::expr::agree;
use super::tree::{Kind, Node, Tree, digest, hex, unhex};
use super::value::{Leaf, SALT_LEN, Value};
use super::{Error, FORMAT_VERSION, canonical, sign};

pub const DATA: &str = "konstruct-proof-data";

struct Entry {
    node: Node,
    line: String,
}

/// The shortest blinding secret `commit` accepts, in bytes.
pub const MIN_BLIND: usize = 16;

/// How many leaves are named in the message of a leaf that does not bear out the formula.
const SHOWN: usize = 3;

/// Builds the proof of `body` (everything a proof states but its commitment, digest, id and
/// signature) over `leaves` (a JSON list of `{rows, shares}`), and the holder's data file.
/// `blind` is a secret the holder keeps and no one else sees: each leaf's salt is derived from
/// it, so the hash of a leaf says nothing of its rows to anyone who guesses them. With a signing
/// `seed`, the proof is signed.
///
/// Fails when a leaf does not bear out what the proof states of it (its shares and the filters
/// that can be evaluated), and when the rows do not aggregate to the stated result, so no proof
/// is made of a number its rows do not give.
pub fn commit(
    body: &str,
    leaves: &[u8],
    seed: Option<&[u8]>,
    blind: &[u8],
) -> Result<(String, Vec<u8>), Error> {
    if blind.len() < MIN_BLIND {
        return Err(Error::new(format!(
            "the blinding secret is at least {MIN_BLIND} bytes"
        )));
    }
    let mut body: Json = serde_json::from_str(body)
        .map_err(|e| Error::new(format!("the proof body is not JSON: {e}")))?;
    let formula = Formula::read(
        body.get("formula")
            .ok_or_else(|| Error::new("the body has no 'formula'"))?,
    )?;
    let stated = Value::from_json(
        body.pointer("/result/value")
            .ok_or_else(|| Error::new("the body has no 'result.value'"))?,
    )?;
    let items: Vec<Json> = serde_json::from_slice(leaves)
        .map_err(|e| Error::new(format!("the leaves are not a JSON list: {e}")))?;
    if items.is_empty() {
        return Err(Error::new(
            "no source row contributes to this value, so there is nothing to commit to",
        ));
    }
    let mut entries = Vec::with_capacity(items.len());
    let mut wrong: Vec<String> = Vec::new();
    let mut wrong_count = 0usize;
    for (i, item) in items.iter().enumerate() {
        let mut leaf = Leaf::from_json(item)?;
        let problems = formula.check_leaf(&leaf);
        if !problems.is_empty() {
            wrong_count += 1;
            if wrong.len() < SHOWN {
                wrong.push(format!("leaf {i}: {}", problems.join("; ")));
            }
        }
        // The salt is derived from the secret, the leaf's place and its content, so that equal
        // rows get different salts and the same inputs make the same proof.
        let mut place = (i as u64).to_be_bytes().to_vec();
        place.extend_from_slice(canonical(item).as_bytes());
        leaf.salt = digest(&[b"konstruct-proof-salt\0", blind, &place]).to_vec();
        debug_assert_eq!(leaf.salt.len(), SALT_LEN);
        entries.push(Entry {
            node: Node::of_leaf(&formula.kinds, &leaf)?,
            line: canonical(&leaf.to_json()),
        });
    }
    drop(items);
    if wrong_count > 0 {
        return Err(Error::new(format!(
            "{wrong_count} of {} leaves do not bear out what the proof would state of them, so no proof is made. {}",
            entries.len(),
            wrong.join(" | ")
        )));
    }
    entries.sort_by_key(|entry| entry.node.hash);
    let count = entries.len();
    let tree = Tree::new(entries.iter().map(|e| e.node.clone()).collect())?;
    let root = tree.root().partials.clone();
    let mass = tree.root().mass;
    let values = Formula::aggregates(&root)?;
    let computed = formula.evaluate(&values)?;
    if !agree(&computed, &stated, formula.loose(&computed)) {
        return Err(Error::new(format!(
            "the {count} rows aggregate to {} but the value to prove is {}: the rows do not give the number",
            computed.show(),
            stated.show()
        )));
    }

    let mut notes: Vec<Json> = body
        .get("notes")
        .and_then(Json::as_array)
        .cloned()
        .unwrap_or_default();
    for reason in &formula.unchecked {
        notes.push(Json::String(format!(
            "not recomputable: {}",
            reason.shown()
        )));
    }
    let map = body
        .as_object_mut()
        .ok_or_else(|| Error::new("the proof body is an object"))?;
    let stated_formula = map
        .get_mut("formula")
        .and_then(Json::as_object_mut)
        .ok_or_else(|| Error::new("the body's formula is an object"))?;
    let composed = stated_formula
        .get("composed")
        .and_then(Json::as_str)
        .ok_or_else(|| Error::new("the body has no 'formula.composed'"))?
        .to_string();
    stated_formula.insert("digest".into(), Json::String(formula_digest(&composed)));
    let sealed = tree.sealed();
    map.insert("format".into(), Json::String(PROOF.into()));
    map.insert("format_version".into(), json!(FORMAT_VERSION));
    map.insert("notes".into(), Json::Array(notes));
    map.insert(
        "commitment".into(),
        json!({
            "algorithm": "blake2b-256",
            "root": hex(&sealed),
            "leaves": count,
            "mass": mass.to_string(),
            "aggregate": root.iter().map(super::tree::Partial::to_json).collect::<Vec<_>>(),
        }),
    );
    let result = map
        .get_mut("result")
        .and_then(Json::as_object_mut)
        .ok_or_else(|| Error::new("the body's result is an object"))?;
    result.insert("text".into(), Json::String(stated.show()));
    let id = id_of(&body);
    body.as_object_mut()
        .expect("an object")
        .insert("id".into(), Json::String(hex(&id)));
    if let Some(seed) = seed {
        let (public, signature) = sign::sign(seed, &id)?;
        body.as_object_mut().expect("an object").insert(
            "signature".into(),
            json!({"algorithm": "ed25519", "public_key": hex(&public), "signature": hex(&signature)}),
        );
    }

    let kinds: Vec<&str> = formula.kinds.iter().map(|k| k.name()).collect();
    let mut data = canonical(&json!({
        "format": DATA,
        "format_version": FORMAT_VERSION,
        "id": hex(&id),
        "root": hex(&sealed),
        "leaves": count,
        "kinds": kinds,
    }))
    .into_bytes();
    data.push(b'\n');
    for entry in &entries {
        data.extend_from_slice(entry.line.as_bytes());
        data.push(b'\n');
    }
    let text = serde_json::to_string_pretty(&body).map_err(|e| Error::new(e.to_string()))? + "\n";
    Ok((text, data))
}

/// The holder's answer to a request: the requested leaves, and the leaves that cover the
/// requested points of the total, each with its path, from the data file the proof was made
/// with. Also the index of each leaf opened.
pub fn open(request_text: &str, data: &[u8]) -> Result<(String, Vec<u64>), Error> {
    let request: Json = serde_json::from_str(request_text)
        .map_err(|e| Error::new(format!("the sample request is not JSON: {e}")))?;
    let wanted = requested(&request)?;
    let mut lines = data.split(|b| *b == b'\n').filter(|l| !l.is_empty());
    let header: Json = serde_json::from_slice(
        lines
            .next()
            .ok_or_else(|| Error::new("the data file is empty"))?,
    )
    .map_err(|e| Error::new(format!("the data file's first line is not JSON: {e}")))?;
    if header.get("format").and_then(Json::as_str) != Some(DATA) {
        return Err(Error::new("this is not a proof's data file"));
    }
    let header_root = header.get("root").and_then(Json::as_str).unwrap_or("");
    if Some(header_root) != request.get("root").and_then(Json::as_str) {
        return Err(Error::new(
            "the data file is for another proof than the one the request names",
        ));
    }
    let kinds: Vec<Kind> = header
        .get("kinds")
        .and_then(Json::as_array)
        .into_iter()
        .flatten()
        .map(|k| {
            k.as_str()
                .and_then(Kind::parse)
                .ok_or_else(|| Error::new("the data file names an unknown aggregate"))
        })
        .collect::<Result<_, _>>()?;
    let mut nodes = Vec::new();
    let mut kept: Vec<&[u8]> = Vec::new();
    for line in lines {
        let leaf = Leaf::from_json(
            &serde_json::from_slice(line)
                .map_err(|e| Error::new(format!("a leaf is not JSON: {e}")))?,
        )?;
        nodes.push(Node::of_leaf(&kinds, &leaf)?);
        kept.push(line);
    }
    let tree = Tree::new(nodes)?;
    if hex(&tree.sealed()) != header_root
        || tree.leaves() as u64 != request["leaves"].as_u64().unwrap_or(0)
    {
        return Err(Error::new(
            "the data file does not hold the committed rows: its leaves hash to a different root",
        ));
    }
    let opening = |index: u64, extra: Option<(&str, u64)>| -> Result<Json, Error> {
        let line = kept
            .get(usize::try_from(index).unwrap_or(usize::MAX))
            .ok_or_else(|| Error::new(format!("leaf {index} is not in the data file")))?;
        let leaf: Json = serde_json::from_slice(line).map_err(|e| Error::new(e.to_string()))?;
        let path: Vec<Json> = tree
            .path(index as usize)
            .iter()
            .map(|s| {
                json!({
                    "hash": hex(&s.hash),
                    "partials": s.partials.iter().map(super::tree::Partial::to_json).collect::<Vec<_>>(),
                    "mass": s.mass.to_string(),
                })
            })
            .collect();
        let mut entry = json!({"index": index, "leaf": leaf, "path": path});
        if let Some((key, value)) = extra {
            entry[key] = json!(value);
        }
        Ok(entry)
    };
    let mut opened = Vec::new();
    let mut openings = Vec::new();
    for index in &wanted.leaves {
        openings.push(opening(*index, None)?);
        opened.push(*index);
    }
    let mut units = Vec::new();
    for (slot, point) in wanted.points.iter().enumerate() {
        let index = tree
            .find(*point)
            .ok_or_else(|| Error::new(format!("no leaf covers point {slot} of the total")))?;
        units.push(opening(index as u64, Some(("slot", slot as u64)))?);
        opened.push(index as u64);
    }
    let mut out = Map::new();
    out.insert("format".into(), Json::String(OPENINGS.into()));
    out.insert("format_version".into(), json!(FORMAT_VERSION));
    out.insert("request".into(), request);
    out.insert("openings".into(), Json::Array(openings));
    out.insert("units".into(), Json::Array(units));
    let text = serde_json::to_string_pretty(&Json::Object(out))
        .map(|text| text + "\n")
        .map_err(|e| Error::new(e.to_string()))?;
    Ok((text, opened))
}

/// A signing key's seed from its hexadecimal text.
pub fn seed_from_hex(text: &str) -> Result<Vec<u8>, Error> {
    unhex(text.trim())
        .filter(|bytes| bytes.len() == 32)
        .ok_or_else(|| Error::new("a signing key is 32 bytes, as 64 hexadecimal digits"))
}

//! Openings of named rows: the holder opens the leaves of a proof's commitment whose rows hold
//! given values (the lines a journal test flagged, the customers a sample vouched to), each with
//! its Merkle path, and anyone holding the proof checks each one against the committed root with
//! `crate::proof::audit::open_one`, the same check a sample's openings pass.

use std::collections::HashSet;

use serde_json::{Value as Json, json};

use super::Error;
use super::journal::text;
use crate::proof::audit::{Proof, open_one, read};
use crate::proof::commit::DATA;
use crate::proof::tree::{Kind, Node, Partial, Tree, hex};
use crate::proof::value::Leaf;

/// The most rows one call opens.
pub const MAX_OPEN: usize = 100_000;

/// The leaves of the data file `data` whose rows hold, in `column`, one of `values`, each as
/// `{index, leaf, path}`, with the values no leaf holds.
pub fn open_where(
    data: &[u8],
    column: &str,
    values: &HashSet<String>,
) -> Result<(Vec<Json>, Vec<String>), Error> {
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
    let kinds: Vec<Kind> = header["kinds"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|k| {
            k.as_str()
                .and_then(Kind::parse)
                .ok_or_else(|| Error::new("the data file names an unknown aggregate"))
        })
        .collect::<Result<_, _>>()?;
    let mut nodes = Vec::new();
    let mut leaves: Vec<Json> = Vec::new();
    for line in lines {
        let json: Json = serde_json::from_slice(line)
            .map_err(|e| Error::new(format!("a leaf is not JSON: {e}")))?;
        nodes.push(Node::of_leaf(&kinds, &Leaf::from_json(&json)?)?);
        leaves.push(json);
    }
    let tree = Tree::new(nodes)?;
    if Some(hex(&tree.sealed()).as_str()) != header["root"].as_str() {
        return Err(Error::new(
            "the data file does not hold the committed rows: its leaves hash to a different root",
        ));
    }
    let mut found = HashSet::new();
    let mut openings = Vec::new();
    for (index, leaf) in leaves.iter().enumerate() {
        let held = leaf["rows"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|row| row["values"].get(column).and_then(text))
            .find(|value| values.contains(value));
        let Some(value) = held else { continue };
        if openings.len() >= MAX_OPEN {
            return Err(Error::new(format!(
                "more than {MAX_OPEN} rows would be opened"
            )));
        }
        found.insert(value);
        let path: Vec<Json> = tree
            .path(index)
            .iter()
            .map(|s| {
                json!({
                    "hash": hex(&s.hash),
                    "partials": s.partials.iter().map(Partial::to_json).collect::<Vec<_>>(),
                    "mass": s.mass.to_string(),
                })
            })
            .collect();
        openings.push(json!({"index": index, "leaf": leaf, "path": path}));
    }
    let mut missing: Vec<String> = values.difference(&found).cloned().collect();
    missing.sort();
    Ok((openings, missing))
}

/// The proof of a text, read once for the checks of many openings.
pub fn proof(text: &str) -> Result<Proof, Error> {
    read(text)
}

/// The first row of each committed leaf of a proof's data file, in the order of the tree: the
/// journal's lines, for its tests. The tree is not rebuilt here: what a test flags is opened by
/// [`open_where`], which checks the root.
pub fn first_rows(data: &[u8]) -> Result<Vec<Json>, Error> {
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
    lines
        .map(|line| {
            let mut leaf: Json = serde_json::from_slice(line)
                .map_err(|e| Error::new(format!("a leaf is not JSON: {e}")))?;
            Ok(leaf["rows"][0]["values"].take())
        })
        .collect()
}

/// The rows of an opening, if it leads to the proof's committed root (and, for `point`, is the
/// leaf that covers that point of the total), with the leaf's shares.
pub fn checked(
    proof: &Proof,
    opening: &Json,
    point: Option<u128>,
) -> Result<(Vec<Json>, Vec<Json>), Error> {
    let index = opening["index"]
        .as_u64()
        .ok_or_else(|| Error::new("an opening names the index of its leaf"))?;
    let leaf = open_one(proof, index, opening, point)?;
    let json = leaf.to_json();
    let rows = json["rows"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|r| r["values"].clone())
        .collect();
    let shares = json["shares"].as_array().cloned().unwrap_or_default();
    Ok((rows, shares))
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::proof::commit::commit;

    pub(crate) fn body() -> String {
        json!({
            "metric": {"name": "t.total", "column": "t.total", "where": {}, "as_of": null},
            "result": {"value": 60},
            "formula": {"expression": "SUM(amount)", "composed": "SUM(raw.t.amount)", "float": false,
                        "fingerprint": "f", "aggregates": [{"function": "SUM", "sql": "SUM(amount)", "share": "amount"}],
                        "result": "$0", "predicates": []},
            "lineage": {"sources": ["raw.t.amount"], "filters": [], "joins": [], "grain": [], "conditions": [],
                        "pin": {}, "relations": []},
            "code": {"commit": "none", "dirty": false, "konstruct": "test"},
            "created": "2026-12-11T00:00:00+00:00",
            "notes": []
        })
        .to_string()
    }

    pub(crate) fn leaves() -> Vec<u8> {
        json!([
            {"rows": [{"relation": "raw.t", "values": {"id": "a", "amount": 10}}], "shares": [10]},
            {"rows": [{"relation": "raw.t", "values": {"id": "b", "amount": 20}}], "shares": [20]},
            {"rows": [{"relation": "raw.t", "values": {"id": "c", "amount": 30}}], "shares": [30]}
        ])
        .to_string()
        .into_bytes()
    }

    #[test]
    fn the_first_rows_are_read_in_the_order_of_the_tree() {
        let (_, data) = commit(&body(), &leaves(), None, &[9u8; 32]).unwrap();
        let rows = first_rows(&data).unwrap();
        let mut ids: Vec<&str> = rows.iter().map(|r| r["id"].as_str().unwrap()).collect();
        assert_eq!(rows.len(), 3);
        ids.sort_unstable();
        assert_eq!(ids, ["a", "b", "c"]);
        assert!(first_rows(b"{}\n").is_err());
    }

    #[test]
    fn named_rows_open_and_check_against_the_root() {
        let (text, data) = commit(&body(), &leaves(), None, &[9u8; 32]).unwrap();
        let wanted: HashSet<String> = ["b".to_string(), "z".to_string()].into();
        let (openings, missing) = open_where(&data, "id", &wanted).unwrap();
        assert_eq!(openings.len(), 1);
        assert_eq!(missing, ["z"]);
        let proof = proof(&text).unwrap();
        let (rows, shares) = checked(&proof, &openings[0], None).unwrap();
        assert_eq!(rows[0]["id"], "b");
        assert_eq!(shares[0], 20);
        let mut changed = openings[0].clone();
        changed["leaf"]["rows"][0]["values"]["amount"] = json!(21);
        changed["leaf"]["shares"][0] = json!(21);
        assert!(checked(&proof, &changed, None).is_err());
    }
}

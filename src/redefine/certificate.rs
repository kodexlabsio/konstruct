//! The certificate of a redefinition: what was found, what was rewritten and where, whether
//! each rewritten column now computes the new definition, and what else moves.
//!
//! Python gathers the facts (the identity test's verdicts, the columns whose formula differs
//! between the build before and the build after); the certificate decides from them whether the
//! redefinition is proved and writes it as text and JSON.
//!
//! It is proved when every rewritten implementation is identical to the new definition, no
//! column that does not depend on a rewritten one has changed, and the text outside the edits is
//! byte for byte what it was. A redefinition that rewrites nothing is not proved: it says that
//! nothing was changed.

use serde_json::{Value, json};

fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("")
}

fn list<'a>(value: &'a Value, key: &str) -> &'a [Value] {
    value
        .get(key)
        .and_then(Value::as_array)
        .map_or(&[], Vec::as_slice)
}

fn status(implementation: &Value) -> &str {
    text(implementation, "status")
}

/// The certificate for the facts in `input`: the same document with its `verdict`, `counts` and
/// the reasons a redefinition is not proved added.
pub fn build(input: &Value) -> Value {
    let implementations = list(input, "implementations");
    let rewritten: Vec<&Value> = implementations
        .iter()
        .filter(|i| status(i) == "rewritten")
        .collect();
    let count = |s: &str| implementations.iter().filter(|i| status(i) == s).count();
    let mut problems: Vec<String> = Vec::new();
    for item in &rewritten {
        let proof = item.get("proof");
        if proof
            .and_then(|p| p.get("identical"))
            .and_then(Value::as_bool)
            != Some(true)
        {
            problems.push(format!(
                "{} does not compute the new definition after its rewrite",
                text(item, "id")
            ));
        }
    }
    if let Some(definition) = input
        .get("definition")
        .filter(|d| text(d, "status") == "rewritten")
        && definition
            .get("proof")
            .and_then(|p| p.get("identical"))
            .and_then(Value::as_bool)
            != Some(true)
    {
        problems.push(format!(
            "{} does not state the new definition after its rewrite",
            text(definition, "path")
        ));
    }
    let downstream = input.get("downstream").unwrap_or(&Value::Null);
    for id in list(downstream, "unexpected") {
        problems.push(format!(
            "{} changed though it does not depend on a rewritten column",
            id.as_str().unwrap_or("")
        ));
    }
    let outside = input.get("outside").unwrap_or(&Value::Null);
    if outside.get("identical").and_then(Value::as_bool) == Some(false) {
        problems.push("text outside the edits changed".to_string());
    }
    let verdict = if rewritten.is_empty() {
        "nothing changed"
    } else if problems.is_empty() {
        "proved"
    } else {
        "not proved"
    };
    let mut out = input.clone();
    out["verdict"] = json!(verdict);
    out["problems"] = json!(problems);
    out["counts"] = json!({
        "found": rewritten.len() + count("found"),
        "rewritten": rewritten.len(),
        "found_not_rewritable": count("found"),
        "similar_not_changed": count("similar"),
        "found_by_meaning": implementations
            .iter()
            .filter(|i| i.get("renamed").and_then(Value::as_bool) == Some(true))
            .count(),
        "not_read": list(input.get("searched").unwrap_or(&Value::Null), "not_read").len(),
        "columns_changed": list(downstream, "changed").len(),
        "columns_unchanged": downstream.get("unchanged").and_then(Value::as_u64).unwrap_or(0),
    });
    out
}

fn place(item: &Value) -> String {
    let path = text(item, "path");
    match item.get("line").and_then(Value::as_u64) {
        Some(line) if !path.is_empty() => format!("{path}:{line}"),
        _ => path.to_string(),
    }
}

/// The certificate as text for a reader.
pub fn render(certificate: &Value) -> String {
    let mut out = String::new();
    let change = certificate.get("change").unwrap_or(&Value::Null);
    out.push_str(&format!("Redefine {}\n", text(certificate, "term")));
    out.push_str(&format!(
        "  {:<9}{}\n           now: {}\n           was: {}\n",
        text(change, "kind"),
        text(change, "summary"),
        text(change, "new"),
        text(change, "old"),
    ));
    let counts = certificate.get("counts").unwrap_or(&Value::Null);
    let n = |k: &str| counts.get(k).and_then(Value::as_u64).unwrap_or(0);
    out.push_str(&format!(
        "  found    {} implementation(s), {} by meaning under another name; {} similar and left alone\n",
        n("found"),
        n("found_by_meaning"),
        n("similar_not_changed")
    ));
    let implementations = list(certificate, "implementations");
    for (heading, wanted) in [
        ("rewritten", "rewritten"),
        ("found, not rewritten", "found"),
        ("similar, not changed", "similar"),
    ] {
        let group: Vec<&Value> = implementations
            .iter()
            .filter(|i| status(i) == wanted)
            .collect();
        if group.is_empty() {
            continue;
        }
        out.push_str(&format!("\n{heading}\n"));
        for item in group {
            out.push_str(&format!(
                "  {}  [{}]  {}\n",
                text(item, "id"),
                text(item, "language"),
                place(item)
            ));
            let how = text(item, "how");
            if !how.is_empty() {
                let renamed = if item.get("renamed").and_then(Value::as_bool) == Some(true) {
                    ", under another name"
                } else {
                    ""
                };
                out.push_str(&format!("    found by {how}{renamed}\n"));
            }
            if let Some(reason) = item.get("reason").and_then(Value::as_str) {
                out.push_str(&format!("    {reason}\n"));
            }
            if let Some(proof) = item.get("proof").filter(|p| !p.is_null()) {
                let identical = proof.get("identical").and_then(Value::as_bool) == Some(true);
                out.push_str(&format!(
                    "    proof    {}\n",
                    if identical {
                        "its formula is identical to the new definition"
                    } else {
                        "its formula is NOT identical to the new definition"
                    }
                ));
                out.push_str(&format!("             now:  {}\n", text(proof, "found")));
                out.push_str(&format!("             want: {}\n", text(proof, "expected")));
                if let Some(bound) = proof.get("bound").and_then(Value::as_str) {
                    out.push_str(&format!("             {bound}\n"));
                }
                if let Some(witness) = proof.get("witness").and_then(Value::as_str) {
                    out.push_str(&format!("             witness: {witness}\n"));
                }
            }
        }
    }
    if let Some(definition) = certificate.get("definition").filter(|d| !d.is_null()) {
        out.push_str("\nthe definition of the term\n");
        out.push_str(&format!(
            "  {}  {}\n",
            text(definition, "language"),
            place(definition)
        ));
        match text(definition, "status") {
            "rewritten" => {
                let identical = definition
                    .get("proof")
                    .and_then(|p| p.get("identical"))
                    .and_then(Value::as_bool)
                    == Some(true);
                out.push_str(&format!(
                    "    rewritten, and {}\n",
                    if identical {
                        "it now states the new filter"
                    } else {
                        "it does NOT state the new filter"
                    }
                ));
            }
            _ => out.push_str(&format!(
                "    not rewritten: {}\n",
                definition
                    .get("reason")
                    .and_then(Value::as_str)
                    .unwrap_or("")
            )),
        }
    }
    let downstream = certificate.get("downstream").unwrap_or(&Value::Null);
    out.push_str("\ndownstream\n");
    out.push_str(&format!(
        "  {} column(s) checked and unchanged, {} change because they depend on a rewritten column\n",
        n("columns_unchanged"),
        n("columns_changed")
    ));
    for item in list(downstream, "changed") {
        let via = text(item, "via");
        let because = if via == text(item, "id") {
            "rewritten".to_string()
        } else {
            format!("through {via}")
        };
        out.push_str(&format!("    {}  ({because})\n", text(item, "id")));
    }
    let exposures = list(downstream, "exposures");
    if exposures.is_empty() {
        out.push_str("  no dashboard or exposure reads a changed column\n");
    } else {
        out.push_str("  numbers that move:\n");
        for item in exposures {
            out.push_str(&format!(
                "    {}  {}\n",
                text(item, "id"),
                text(item, "path")
            ));
        }
    }
    if let Some(searched) = certificate.get("searched").filter(|v| !v.is_null()) {
        out.push_str("\nsearched\n");
        for input in list(searched, "inputs") {
            let count = input.get("count").and_then(Value::as_u64).unwrap_or(0);
            out.push_str(&format!("  {:<34}{count}\n", text(input, "name")));
        }
        let not_read = list(searched, "not_read");
        if !not_read.is_empty() {
            out.push_str(&format!(
                "  {} found but not read, so not compared:\n",
                not_read.len()
            ));
            for item in not_read {
                out.push_str(&format!("    {}  {}\n", place(item), text(item, "reason")));
            }
        }
        let missed: Vec<&str> = list(searched, "not_searched")
            .iter()
            .filter_map(Value::as_str)
            .collect();
        if !missed.is_empty() {
            out.push_str(&format!("  not searched: {}\n", missed.join("; ")));
        }
    }
    for problem in list(certificate, "problems") {
        out.push_str(&format!("\nproblem  {}\n", problem.as_str().unwrap_or("")));
    }
    out.push_str(&format!("\nverdict  {}\n", text(certificate, "verdict")));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts(identical: bool, unexpected: &[&str]) -> Value {
        json!({
            "term": "Active customers",
            "change": {"kind": "where", "old": "a", "new": "b", "summary": "s"},
            "implementations": [
                {"id": "t.a", "status": "rewritten", "language": "sql", "path": "f.sql", "line": 3,
                 "how": "both", "renamed": false, "proof": {"identical": identical, "found": "x", "expected": "x"}},
                {"id": "t.b", "status": "similar", "language": "sql", "path": "g.sql", "line": 1,
                 "reason": "counts rows"},
                {"id": "t.c", "status": "found", "language": "dax", "path": "m.tmdl", "line": 9,
                 "how": "meaning", "renamed": true, "reason": "DAX is not rewritten"},
            ],
            "downstream": {"unchanged": 7, "changed": [{"id": "t.d", "via": "t.a"}],
                           "unexpected": unexpected, "exposures": [{"id": "looker.view.o", "path": "o.lkml"}]},
            "outside": {"identical": true},
            "definition": {"status": "rewritten", "language": "definitions.yml", "path": "definitions.yml",
                           "line": 3, "proof": {"identical": true}},
        })
    }

    #[test]
    fn it_is_proved_when_every_rewrite_is_identical_and_nothing_else_moved() {
        let c = build(&facts(true, &[]));
        assert_eq!(c["verdict"], "proved");
        assert_eq!(c["counts"]["rewritten"], 1);
        assert_eq!(c["counts"]["found"], 2);
        assert_eq!(c["counts"]["found_by_meaning"], 1);
        assert_eq!(c["counts"]["similar_not_changed"], 1);
        assert_eq!(c["counts"]["columns_unchanged"], 7);
    }

    #[test]
    fn a_rewrite_that_is_not_identical_is_not_proved() {
        let c = build(&facts(false, &[]));
        assert_eq!(c["verdict"], "not proved");
        assert!(c["problems"][0].as_str().unwrap().contains("t.a"));
    }

    #[test]
    fn an_unexpected_change_downstream_is_not_proved() {
        let c = build(&facts(true, &["t.z"]));
        assert_eq!(c["verdict"], "not proved");
    }

    #[test]
    fn a_definition_that_does_not_state_the_new_filter_is_not_proved() {
        let mut input = facts(true, &[]);
        input["definition"]["proof"]["identical"] = json!(false);
        let c = build(&input);
        assert_eq!(c["verdict"], "not proved");
        assert!(
            c["problems"][0]
                .as_str()
                .unwrap()
                .contains("definitions.yml")
        );
    }

    #[test]
    fn a_rewritten_column_is_not_said_to_depend_on_itself() {
        let text = render(&build(&facts(true, &[])));
        assert!(text.contains("t.d  (through t.a)"), "{text}");
        let mut input = facts(true, &[]);
        input["downstream"]["changed"] = json!([{"id": "t.a", "via": "t.a"}]);
        assert!(render(&build(&input)).contains("t.a  (rewritten)"));
    }

    #[test]
    fn what_was_searched_and_what_was_not_read_are_said() {
        let mut input = facts(true, &[]);
        input["searched"] = json!({
            "inputs": [{"name": "columns with a formula", "count": 12}],
            "not_read": [{"path": "a.lkml", "line": 4, "reason": "uses ${other.f}"}],
            "not_searched": ["notebooks"],
        });
        let c = build(&input);
        assert_eq!(c["counts"]["not_read"], 1);
        let text = render(&c);
        for expected in [
            "searched\n",
            "columns with a formula",
            "a.lkml:4  uses ${other.f}",
            "not searched: notebooks",
        ] {
            assert!(text.contains(expected), "{expected}\n{text}");
        }
    }

    #[test]
    fn nothing_rewritten_is_not_a_proof() {
        let mut input = facts(true, &[]);
        input["implementations"] = json!([]);
        assert_eq!(build(&input)["verdict"], "nothing changed");
    }

    #[test]
    fn the_text_names_each_group_and_the_verdict() {
        let text = render(&build(&facts(true, &[])));
        for expected in [
            "rewritten\n",
            "similar, not changed\n",
            "found, not rewritten\n",
            "f.sql:3",
            "m.tmdl:9",
            "under another name",
            "looker.view.o",
            "verdict  proved",
        ] {
            assert!(text.contains(expected), "{expected}\n{text}");
        }
    }
}

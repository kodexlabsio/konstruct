//! How a company's definition of a KPI departs from the standard one: each scenario of the KPI
//! (a one-off charge, a downgrade, a new customer) is made into one source row of the company's
//! own relations, through the binding of roles to columns, and run through the formula the proof
//! states: its filters, each aggregate's share of the row and the result formula, evaluated by
//! `crate::proof::expr` exactly as an audit recomputes an opened row. Where the company's formula
//! counts what the standard leaves out, leaves out what it counts, or gives another value, that
//! is a deviation, stated with both answers.

use std::collections::BTreeMap;

use serde_json::{Value as Json, json};

use crate::proof::expr::{Context, agree, parse};
use crate::proof::value::{Dec, SourceRow, Value};

enum Outcome {
    Excluded,
    Value(Value),
}

fn outcome(proof: &Json, rows: &[SourceRow]) -> Result<Outcome, String> {
    let formula = &proof["formula"];
    let context = Context {
        rows,
        aggregates: &[],
    };
    for predicate in formula["predicates"].as_array().into_iter().flatten() {
        let text = predicate
            .as_str()
            .ok_or("a filter of the proof is not text")?;
        let value = parse(text)
            .and_then(|e| e.eval(&context))
            .map_err(|e| format!("the filter {text} cannot be evaluated on it: {e}"))?;
        match value {
            Value::Bool(true) => {}
            Value::Bool(false) | Value::Null => return Ok(Outcome::Excluded),
            other => {
                return Err(format!(
                    "the filter {text} gives {}, not a condition",
                    other.show()
                ));
            }
        }
    }
    let mut aggregates = Vec::new();
    for aggregate in formula["aggregates"].as_array().into_iter().flatten() {
        let Some(share) = aggregate["share"].as_str() else {
            return Err(format!(
                "the proof states no share of a row for {} (an aggregate of aggregates), so no single row can be run through it",
                aggregate["sql"].as_str().unwrap_or("an aggregate")
            ));
        };
        let value = parse(share)
            .and_then(|e| e.eval(&context))
            .map_err(|e| format!("the share {share} cannot be evaluated on it: {e}"))?;
        aggregates.push(value);
    }
    let result = formula["result"]
        .as_str()
        .ok_or("the proof states no result formula")?;
    let context = Context {
        rows,
        aggregates: &aggregates,
    };
    parse(result)
        .and_then(|e| e.eval(&context))
        .map(Outcome::Value)
        .map_err(|e| format!("the result formula {result} cannot be evaluated on it: {e}"))
}

fn rows_of(scenario: &Json, binding: &Json) -> Result<Vec<SourceRow>, (&'static str, String)> {
    let mut rows: BTreeMap<String, BTreeMap<String, Value>> = BTreeMap::new();
    for (role, given) in scenario["row"].as_object().into_iter().flatten() {
        let given = given.as_str().unwrap_or_default();
        let bound = &binding[role.as_str()];
        let Some(column) = bound["column"].as_str() else {
            return Err((
                "undecided",
                format!("no column of yours is bound to the role `{role}`"),
            ));
        };
        let Some((relation, name)) = column.rsplit_once('.') else {
            return Err((
                "undecided",
                format!("{column} is not a column of a relation"),
            ));
        };
        let value = if bound.get("values").is_some() {
            match bound["values"][given].as_str() {
                Some(value) => Value::Text(value.to_owned()),
                None => {
                    return Err((
                        "not_applicable",
                        format!(
                            "{column} holds no value that reads as {}",
                            given.replace('_', "-")
                        ),
                    ));
                }
            }
        } else {
            Value::Num(Dec::parse(given).map_err(|e| ("undecided", e.0))?)
        };
        rows.entry(relation.to_owned())
            .or_default()
            .insert(name.to_owned(), value);
    }
    Ok(rows
        .into_iter()
        .map(|(relation, values)| SourceRow { relation, values })
        .collect())
}

/// Each scenario of `kpi` run through `proof`'s formula with `binding`: its status (`agrees`,
/// `differs`, `not_applicable` when the company has no such case, or `undecided`), what the
/// standard and the company's formula give, and a sentence. `differs` counts the deviations.
pub fn deviations(kpi: &Json, binding: &Json, proof: &Json) -> Json {
    let mut checked = Vec::new();
    let mut differs = 0usize;
    for scenario in kpi["scenarios"].as_array().into_iter().flatten() {
        let says = scenario["says"].as_str().unwrap_or_default();
        let standard = scenario["standard"].as_str();
        let shown_standard = standard.unwrap_or("left out");
        let mut entry = json!({
            "id": scenario["id"],
            "says": says,
            "standard": shown_standard,
        });
        let (status, yours, detail) = match rows_of(scenario, binding) {
            Err((status, why)) => (status, Json::Null, why),
            Ok(rows) => match outcome(proof, &rows) {
                Err(why) => ("undecided", Json::Null, why),
                Ok(Outcome::Excluded) if standard.is_none() => (
                    "agrees",
                    json!("left out"),
                    format!("{says}: left out, as the standard leaves it out"),
                ),
                Ok(Outcome::Excluded) => (
                    "differs",
                    json!("left out"),
                    format!("{says}: yours leaves it out; the standard gives {shown_standard}"),
                ),
                Ok(Outcome::Value(value)) => match standard {
                    None => (
                        "differs",
                        json!(value.show()),
                        format!(
                            "{says}: yours counts it (giving {}); the standard leaves it out",
                            value.show()
                        ),
                    ),
                    Some(expected) => {
                        let expected_value = Dec::parse(expected).map(Value::Num);
                        let same = expected_value.is_ok_and(|e| agree(&value, &e, true));
                        if same {
                            (
                                "agrees",
                                json!(value.show()),
                                format!("{says}: {expected}, as the standard gives"),
                            )
                        } else {
                            (
                                "differs",
                                json!(value.show()),
                                format!(
                                    "{says}: yours gives {}; the standard gives {expected}",
                                    value.show()
                                ),
                            )
                        }
                    }
                },
            },
        };
        if status == "differs" {
            differs += 1;
        }
        entry["status"] = json!(status);
        entry["yours"] = yours;
        entry["detail"] = json!(detail);
        checked.push(entry);
    }
    json!({"scenarios": checked, "differs": differs})
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::diligence::catalogue::catalogue;

    fn proof(aggregates: Json, predicates: Json, result: &str) -> Json {
        json!({"formula": {"aggregates": aggregates, "predicates": predicates, "result": result}})
    }

    #[test]
    fn arr_that_counts_one_off_charges_differs_from_the_standard() {
        let all = catalogue();
        let binding = json!({
            "amount": {"column": "c.raw.lines.amount"},
            "charge": {"column": "c.raw.lines.line_type", "values": {"recurring": "subscription", "one_off": "one_off"}},
        });
        let theirs = proof(
            json!([{"function": "SUM", "share": "c.raw.lines.amount"}]),
            json!([]),
            "$0 * 12",
        );
        let found = deviations(&all[0], &binding, &theirs);
        let status: Vec<&str> = found["scenarios"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["status"].as_str().unwrap())
            .collect();
        assert_eq!(status, ["agrees", "differs", "not_applicable"]);
        assert_eq!(found["differs"], 1);
        assert!(
            found["scenarios"][1]["detail"]
                .as_str()
                .unwrap()
                .contains("yours counts it (giving 12000)")
        );
        // With the filter the standard asks for, nothing differs.
        let standard = proof(
            json!([{"function": "SUM", "share": "c.raw.lines.amount"}]),
            json!(["c.raw.lines.line_type = 'subscription'"]),
            "$0 * 12",
        );
        assert_eq!(deviations(&all[0], &binding, &standard)["differs"], 0);
    }

    #[test]
    fn retention_that_ignores_downgrades_differs_on_the_downgrade_only() {
        let all = catalogue();
        let binding = json!({"start": {"column": "c.raw.m.ago"}, "end": {"column": "c.raw.m.now"}});
        let theirs = proof(
            json!([
                {"function": "SUM", "share": "CASE WHEN c.raw.m.now = 0 THEN 0 ELSE c.raw.m.ago END"},
                {"function": "SUM", "share": "c.raw.m.ago"},
            ]),
            json!(["c.raw.m.ago > 0"]),
            "$0 / $1",
        );
        let found = deviations(&all[2], &binding, &theirs);
        let status: Vec<&str> = found["scenarios"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["status"].as_str().unwrap())
            .collect();
        assert_eq!(status, ["agrees", "differs", "agrees", "agrees"]);
        let nested = proof(
            json!([{"function": "MAX", "sql": "MAX(x)"}]),
            json!([]),
            "$0",
        );
        assert_eq!(
            deviations(&all[2], &binding, &nested)["scenarios"][0]["status"],
            "undecided"
        );
    }
}

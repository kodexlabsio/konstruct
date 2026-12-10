//! Which of the company's columns plays each role of a KPI's standard definition, and which of
//! its values names each kind of charge. Found by the words of the names; the pack records the
//! binding, so the counterparty sees what each scenario was run with, and an agent may give one.

use serde_json::{Map, Value as Json, json};

use super::catalogue::words;

fn tokens(name: &str) -> Vec<String> {
    words(&name.replace('_', " "))
        .split(' ')
        .filter(|t| !t.is_empty())
        .map(str::to_owned)
        .collect()
}

/// Whether the words of `wanted` appear together, in order, in `name`.
fn names(name: &str, wanted: &str) -> bool {
    let have = tokens(name);
    let want = tokens(wanted);
    !want.is_empty() && have.windows(want.len()).any(|w| w == want.as_slice())
}

fn is_key(name: &str) -> bool {
    let last = tokens(name).pop().unwrap_or_default();
    matches!(last.as_str(), "id" | "key" | "uuid" | "pk" | "sk")
}

/// The binding of `kpi`'s roles to `columns` (each `{"column": full name, "name": short name}`),
/// with the company's value for each kind of a category role from `values` (by full column name,
/// the distinct values found). A role no column matches is left out.
pub fn bind(kpi: &Json, columns: &[Json], values: &Map<String, Json>) -> Json {
    let mut out = Map::new();
    let mut used: Vec<String> = Vec::new();
    for role in kpi["roles"].as_array().into_iter().flatten() {
        let Some(name) = role["role"].as_str() else {
            continue;
        };
        let wanted: Vec<&str> = role["words"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Json::as_str)
            .collect();
        let found = wanted.iter().find_map(|word| {
            columns.iter().find(|c| {
                let short = c["name"].as_str().unwrap_or_default();
                let full = c["column"].as_str().unwrap_or_default();
                !is_key(short) && !used.iter().any(|u| u == full) && names(short, word)
            })
        });
        let Some(column) = found.and_then(|c| c["column"].as_str()) else {
            continue;
        };
        used.push(column.to_owned());
        let mut bound = json!({"column": column});
        if role["kind"] == "category" {
            let seen: Vec<&str> = values
                .get(column)
                .and_then(Json::as_array)
                .into_iter()
                .flatten()
                .filter_map(Json::as_str)
                .collect();
            let mut kinds = Map::new();
            for (kind, said) in role["categories"].as_object().into_iter().flatten() {
                let said: Vec<String> = said
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Json::as_str)
                    .map(|s| words(&s.replace(['_', '-'], " ")))
                    .collect();
                if let Some(value) = seen.iter().find(|v| {
                    let have = format!(" {} ", words(&v.replace(['_', '-'], " ")));
                    said.iter().any(|s| have.contains(&format!(" {s} ")))
                }) {
                    kinds.insert(kind.clone(), Json::String((*value).to_owned()));
                }
            }
            bound["values"] = Json::Object(kinds);
        }
        out.insert(name.to_owned(), bound);
    }
    Json::Object(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::diligence::catalogue::catalogue;

    fn columns(names: &[&str]) -> Vec<Json> {
        names
            .iter()
            .map(|n| json!({"column": format!("db.raw.t.{n}"), "name": n}))
            .collect()
    }

    #[test]
    fn roles_find_their_columns_and_kinds_their_values() {
        let all = catalogue();
        let arr = &all[0];
        let values = json!({"db.raw.t.line_type": ["subscription", "one_off", "services"]});
        let bound = bind(
            arr,
            &columns(&["line_id", "customer_id", "line_type", "amount", "cost"]),
            values.as_object().unwrap(),
        );
        assert_eq!(bound["amount"]["column"], "db.raw.t.amount");
        assert_eq!(bound["charge"]["values"]["recurring"], "subscription");
        assert_eq!(bound["charge"]["values"]["one_off"], "one_off");
        assert_eq!(bound["charge"]["values"]["services"], "services");
        let retention = &all[1];
        let bound = bind(
            retention,
            &columns(&["customer_id", "mrr_year_ago", "mrr_now"]),
            &Map::new(),
        );
        assert_eq!(bound["start"]["column"], "db.raw.t.mrr_year_ago");
        assert_eq!(bound["end"]["column"], "db.raw.t.mrr_now");
        assert!(
            bind(retention, &columns(&["customer_id"]), &Map::new())
                .as_object()
                .unwrap()
                .is_empty()
        );
    }
}

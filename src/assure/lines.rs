//! The financial statement lines an audit asks for: the standard ones (revenue, receivables,
//! deferred revenue, cash receipts and cost of sales), with the names a company's governed
//! definitions may give each, or those a request file names.

use serde_json::{Value as Json, json};

use super::Error;

/// The most lines a request may name.
pub const MAX_LINES: usize = 64;

/// The standard lines, and the two populations the procedures rest on: the customer master the
/// sample vouches to, and the journal the journal entry tests read.
pub fn catalogue() -> Vec<Json> {
    vec![
        json!({"key": "revenue", "title": "Revenue", "kind": "flow", "role": "sample",
               "names": ["revenue", "sales", "turnover", "total revenue", "net revenue"]}),
        json!({"key": "receivables", "title": "Trade receivables", "kind": "balance", "role": "line",
               "names": ["receivables", "trade receivables", "accounts receivable", "debtors", "ar"]}),
        json!({"key": "deferred_revenue", "title": "Deferred revenue", "kind": "balance", "role": "line",
               "names": ["deferred revenue", "unearned revenue", "contract liabilities", "deferred income"]}),
        json!({"key": "cash_receipts", "title": "Cash receipts", "kind": "flow", "role": "line",
               "names": ["cash receipts", "receipts", "cash received", "cash collected"]}),
        json!({"key": "cost_of_sales", "title": "Cost of sales", "kind": "flow", "role": "line",
               "names": ["cost of sales", "cost of revenue", "cost of goods sold", "cogs"]}),
    ]
}

/// The evidence populations: the customer master and the journal.
pub fn evidence() -> Vec<Json> {
    vec![
        json!({"key": "customer_master", "title": "Customer master", "kind": "population", "role": "evidence",
               "names": ["customer master", "customers", "customer count"]}),
        json!({"key": "journal", "title": "Journal", "kind": "flow", "role": "journal",
               "names": ["journal", "journal total", "general ledger", "journal entries"]}),
    ]
}

fn key_of(name: &str) -> String {
    let mut key = String::new();
    for c in name.trim().to_lowercase().chars() {
        if c.is_ascii_alphanumeric() {
            key.push(c);
        } else if !key.ends_with('_') && !key.is_empty() {
            key.push('_');
        }
    }
    key.trim_end_matches('_').to_string()
}

/// The lines a request (`{"lines": [...]}`, each a name or `{name, names}`) asks for, each the
/// standard line its name is one of, or a line of its own; the standard lines without a request.
pub fn requested(request: Option<&Json>) -> Result<Vec<Json>, Error> {
    let standard = catalogue();
    let Some(request) = request else {
        return Ok(standard);
    };
    let items = request["lines"]
        .as_array()
        .ok_or_else(|| Error::new("a request lists its statement lines under `lines`"))?;
    if items.is_empty() || items.len() > MAX_LINES {
        return Err(Error::new(format!(
            "a request names from 1 to {MAX_LINES} statement lines"
        )));
    }
    let mut lines: Vec<Json> = Vec::new();
    for item in items {
        let (name, extra): (String, Vec<String>) = match item {
            Json::String(name) => (name.clone(), Vec::new()),
            Json::Object(map) => (
                map.get("name")
                    .and_then(Json::as_str)
                    .ok_or_else(|| Error::new("a statement line in a request has a name"))?
                    .to_string(),
                map.get("names")
                    .and_then(Json::as_array)
                    .into_iter()
                    .flatten()
                    .filter_map(Json::as_str)
                    .map(str::to_string)
                    .collect(),
            ),
            _ => return Err(Error::new("a statement line is a name or {name, names}")),
        };
        if name.trim().is_empty() || name.len() > 200 {
            return Err(Error::new("a statement line's name is 1 to 200 characters"));
        }
        let lowered = name.trim().to_lowercase();
        let line = standard
            .iter()
            .find(|l| {
                l["key"] == key_of(&name)
                    || l["names"]
                        .as_array()
                        .is_some_and(|n| n.iter().any(|n| n.as_str() == Some(lowered.as_str())))
            })
            .cloned()
            .unwrap_or_else(|| {
                let mut names = vec![lowered.clone()];
                names.extend(extra.iter().map(|n| n.to_lowercase()));
                json!({"key": key_of(&name), "title": name.trim(), "kind": "flow", "role": "line",
                       "names": names})
            });
        if !lines.iter().any(|l| l["key"] == line["key"]) {
            lines.push(line);
        }
    }
    Ok(lines)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_request_names_standard_lines_by_any_name_and_lines_of_its_own() {
        assert_eq!(requested(None).unwrap().len(), 5);
        let lines = requested(Some(&json!({"lines": ["Turnover", "debtors",
            {"name": "Other income", "names": ["sundry income"]}, "revenue"]})))
        .unwrap();
        let keys: Vec<&str> = lines.iter().map(|l| l["key"].as_str().unwrap()).collect();
        assert_eq!(keys, ["revenue", "receivables", "other_income"]);
        assert_eq!(lines[2]["names"], json!(["other income", "sundry income"]));
        assert!(requested(Some(&json!({"lines": []}))).is_err());
        assert!(requested(Some(&json!({"kpis": []}))).is_err());
    }
}

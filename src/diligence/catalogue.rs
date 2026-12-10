//! The standard KPIs a diligence request asks for, each with its standard definition, the roles
//! that definition reads and the scenarios that tell another definition from it.

use serde_json::{Value as Json, json};

use super::Error;

/// A scenario's row: each role's value, a number as text or a kind by its standard name.
fn row(values: &[(&str, &str)]) -> Json {
    Json::Object(
        values
            .iter()
            .map(|(k, v)| ((*k).to_owned(), Json::String((*v).to_owned())))
            .collect(),
    )
}

fn scenario(id: &str, says: &str, values: &[(&str, &str)], standard: Option<&str>) -> Json {
    json!({"id": id, "says": says, "row": row(values), "standard": standard})
}

const AMOUNT_WORDS: &[&str] = &["amount", "mrr", "arr", "value", "price", "revenue", "net"];
const CHARGE_WORDS: &[&str] = &[
    "line_type",
    "charge_type",
    "type",
    "kind",
    "category",
    "recurring",
    "class",
];
const START_WORDS: &[&str] = &[
    "year_ago",
    "ago",
    "start",
    "prior",
    "previous",
    "opening",
    "begin",
    "last_year",
    "before",
];
const END_WORDS: &[&str] = &["now", "end", "current", "closing", "latest", "after"];

fn charge_role() -> Json {
    json!({
        "role": "charge",
        "says": "the kind of a charge",
        "kind": "category",
        "words": CHARGE_WORDS,
        "categories": {
            "recurring": ["subscription", "recurring", "plan", "licence", "license", "saas", "seat"],
            "one_off": ["one_off", "oneoff", "one-off", "one off", "setup", "set_up", "set-up", "implementation", "onboarding"],
            "services": ["services", "service", "professional", "consulting", "training"],
        },
    })
}

fn number_role(role: &str, says: &str, words: &[&str]) -> Json {
    json!({"role": role, "says": says, "kind": "number", "words": words})
}

fn retention_roles() -> Json {
    json!([
        number_role(
            "start",
            "a customer's recurring revenue twelve months before",
            START_WORDS
        ),
        number_role(
            "end",
            "the same customer's recurring revenue now",
            END_WORDS
        ),
    ])
}

/// Every standard KPI, in the order a request lists them.
pub fn catalogue() -> Json {
    json!([
        {
            "key": "arr",
            "title": "Annual recurring revenue",
            "names": ["annual recurring revenue", "arr", "annualised recurring revenue"],
            "question": "What is the annual recurring revenue at the end of each period?",
            "unit": "currency",
            "kind": "stock",
            "standard": "Twelve times the monthly recurring revenue of the subscriptions active at the end of the period. One-off charges (set-up and implementation fees), professional services and usage that is not contracted are left out.",
            "roles": [number_role("amount", "the amount of a charge", AMOUNT_WORDS), charge_role()],
            "scenarios": [
                scenario("recurring_charge", "a subscription charge of 1000 in the month", &[("amount", "1000"), ("charge", "recurring")], Some("12000")),
                scenario("one_off_charge", "a one-off charge (a set-up fee) of 1000 in the month", &[("amount", "1000"), ("charge", "one_off")], None),
                scenario("services_charge", "a professional services charge of 1000 in the month", &[("amount", "1000"), ("charge", "services")], None),
            ],
        },
        {
            "key": "nrr",
            "title": "Net revenue retention",
            "names": ["net revenue retention", "nrr", "net dollar retention", "ndr", "net retention"],
            "question": "What share of the recurring revenue of twelve months ago do the same customers bring now, with expansion?",
            "unit": "ratio",
            "kind": "stock",
            "standard": "The recurring revenue now of the customers who had recurring revenue twelve months before, over their recurring revenue then. Expansion, contraction and cancellation all count; customers won since are left out.",
            "roles": retention_roles(),
            "scenarios": retention(&["1.2", "0.8", "0"]),
        },
        {
            "key": "grr",
            "title": "Gross revenue retention",
            "names": ["gross revenue retention", "grr", "gross dollar retention", "gross retention"],
            "question": "What share of the recurring revenue of twelve months ago is kept, before expansion?",
            "unit": "ratio",
            "kind": "stock",
            "standard": "The recurring revenue of twelve months before that the same customers still bring, each customer counted at no more than it brought then, over that revenue. Contraction (downgrades) and cancellation reduce it; expansion does not raise it; customers won since are left out.",
            "roles": retention_roles(),
            "scenarios": retention(&["1", "0.8", "0"]),
        },
        {
            "key": "logo_churn",
            "title": "Logo churn",
            "names": ["logo churn", "customer churn", "customer churn rate", "churn rate", "logo churn rate"],
            "question": "What share of the customers of twelve months ago have cancelled?",
            "unit": "ratio",
            "kind": "stock",
            "standard": "The customers who had recurring revenue twelve months before and have none now, over the customers who had recurring revenue then. A downgrade is not a cancellation; customers won since are left out.",
            "roles": retention_roles(),
            "scenarios": retention(&["0", "0", "1"]),
        },
        {
            "key": "gross_margin",
            "title": "Gross margin",
            "names": ["gross margin", "gross margin percent", "gross margin rate"],
            "question": "What share of revenue is left after the cost of delivering it?",
            "unit": "ratio",
            "kind": "flow",
            "standard": "Revenue less the cost of revenue (hosting, support and delivery), over revenue, for the period.",
            "roles": [
                number_role("amount", "the amount of a charge", AMOUNT_WORDS),
                number_role("cost", "the cost of delivering it", &["cost", "cogs", "cost_of_revenue", "expense"]),
            ],
            "scenarios": [
                scenario("charge_with_cost", "a charge of 1000 that cost 300 to deliver", &[("amount", "1000"), ("cost", "300")], Some("0.7")),
            ],
        },
        {
            "key": "revenue",
            "title": "Revenue",
            "names": ["revenue", "total revenue", "recognised revenue", "net revenue"],
            "question": "What revenue was recognised in each period?",
            "unit": "currency",
            "kind": "flow",
            "standard": "Everything invoiced for the period, recurring or not.",
            "roles": [number_role("amount", "the amount of a charge", AMOUNT_WORDS), charge_role()],
            "scenarios": [
                scenario("recurring_charge", "a subscription charge of 1000 in the month", &[("amount", "1000"), ("charge", "recurring")], Some("1000")),
                scenario("one_off_charge", "a one-off charge (a set-up fee) of 1000 in the month", &[("amount", "1000"), ("charge", "one_off")], Some("1000")),
            ],
        },
        {
            "key": "revenue_concentration",
            "title": "Revenue concentration",
            "names": ["revenue concentration", "customer concentration", "largest customer share", "top customer share"],
            "question": "How much of the period's revenue comes from the largest customer?",
            "unit": "ratio",
            "kind": "flow",
            "standard": "The largest customer's revenue for the period over the period's revenue. The customers behind it can be checked against the counterparty's own records with `konstruct diligence match`.",
            "roles": [],
            "scenarios": [],
        },
    ])
}

fn retention(answers: &[&str; 3]) -> Json {
    json!([
        scenario(
            "expansion",
            "a customer that went from 100 to 120 a month",
            &[("start", "100"), ("end", "120")],
            Some(answers[0])
        ),
        scenario(
            "downgrade",
            "a customer that downgraded from 100 to 80 a month",
            &[("start", "100"), ("end", "80")],
            Some(answers[1])
        ),
        scenario(
            "cancellation",
            "a customer that went from 100 a month to nothing",
            &[("start", "100"), ("end", "0")],
            Some(answers[2])
        ),
        scenario(
            "new_customer",
            "a customer won in the last twelve months, now at 50 a month",
            &[("start", "0"), ("end", "50")],
            None
        ),
    ])
}

/// The most KPIs a request may ask for.
pub const MAX_REQUESTED: usize = 64;

/// The KPIs a request asks for: the catalogue when there is no request, or each of the request's
/// `kpis`, a catalogue key or name, or `{"name", "question"}` for a KPI the catalogue does not
/// hold (which then has no standard definition to be compared with).
pub fn requested(request: Option<&Json>) -> Result<Vec<Json>, Error> {
    let all = catalogue();
    let standard = all.as_array().expect("a list");
    let Some(request) = request else {
        return Ok(standard.clone());
    };
    let items = request
        .get("kpis")
        .and_then(Json::as_array)
        .ok_or_else(|| Error::new("a request lists the KPIs asked for under `kpis`"))?;
    if items.is_empty() || items.len() > MAX_REQUESTED {
        return Err(Error::new(format!(
            "a request asks for between 1 and {MAX_REQUESTED} KPIs"
        )));
    }
    let mut out: Vec<Json> = Vec::new();
    for item in items {
        let (name, question) = match item {
            Json::String(name) => (name.clone(), None),
            Json::Object(map) => (
                map.get("name")
                    .or_else(|| map.get("key"))
                    .and_then(Json::as_str)
                    .ok_or_else(|| Error::new("each KPI of a request has a `name`"))?
                    .to_owned(),
                map.get("question")
                    .and_then(Json::as_str)
                    .map(str::to_owned),
            ),
            _ => return Err(Error::new("each KPI of a request is a name or an object")),
        };
        let name = name.trim();
        if name.is_empty() || name.len() > 200 || name.chars().any(char::is_control) {
            return Err(Error::new(
                "a KPI's name is between 1 and 200 characters, with no control characters",
            ));
        }
        let wanted = words(name);
        let mut found = standard
            .iter()
            .find(|k| {
                k["key"] == name
                    || k["names"].as_array().is_some_and(|n| {
                        n.iter()
                            .any(|n| n.as_str().map(words) == Some(wanted.clone()))
                    })
            })
            .cloned()
            .unwrap_or_else(|| {
                json!({
                    "key": key_of(name),
                    "title": name,
                    "names": [wanted],
                    "question": null,
                    "unit": null,
                    "kind": "stock",
                    "standard": null,
                    "roles": [],
                    "scenarios": [],
                })
            });
        if let Some(question) = question {
            found["question"] = Json::String(question.chars().take(500).collect());
        }
        if !out.iter().any(|k| k["key"] == found["key"]) {
            out.push(found);
        }
    }
    Ok(out)
}

/// A name as lower-case words joined by single spaces.
pub fn words(name: &str) -> String {
    name.chars()
        .map(|c| {
            if c.is_alphanumeric() {
                c.to_ascii_lowercase()
            } else {
                ' '
            }
        })
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn key_of(name: &str) -> String {
    words(name).replace(' ', "_")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_catalogue_is_the_request_by_default_and_a_request_picks_from_it() {
        let all = requested(None).unwrap();
        assert_eq!(all.len(), 7);
        let request = json!({"kpis": ["ARR", {"name": "Net dollar retention"}, {"name": "Burn multiple", "question": "How much is burned per unit of new ARR?"}, "arr"]});
        let picked = requested(Some(&request)).unwrap();
        let keys: Vec<&str> = picked.iter().map(|k| k["key"].as_str().unwrap()).collect();
        assert_eq!(keys, ["arr", "nrr", "burn_multiple"]);
        assert!(picked[2]["standard"].is_null());
        assert!(requested(Some(&json!({"kpis": []}))).is_err());
        assert!(requested(Some(&json!({"kpis": ["a\u{7}"]}))).is_err());
    }
}

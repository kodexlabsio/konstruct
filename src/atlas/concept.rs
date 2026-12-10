//! Naming a metric, and finding the concept of the atlas it is.

use super::model::Atlas;
use crate::vector::text;

/// Words that qualify a measure without changing which one it is.
const MODIFIERS: &[&str] = &[
    "overall",
    "final",
    "all",
    "the",
    "calc",
    "calculated",
    "adjusted",
    "agg",
    "metric",
    "kpi",
];

/// Words that qualify a measure only at the start of its name: `total orders` is `orders`, but
/// `order total` is the amount of an order, and `payment total` is not `payment`.
const LEADING: &[&str] = &["total", "sum"];

/// Words that make a measure a rate of something. They stay in the key, last, so that a refund
/// rate is not a refund, and are one word between them.
const RATES: &[&str] = &["rate", "ratio", "percentage", "pct"];

/// Words the search by meaning folds into a neighbour that is another measure: `margin` is not
/// `profit`, which it is a share of.
const DISTINCT: &[&str] = &["margin"];

/// Words that name a measure only beside another: `amount` alone is every amount.
const GENERIC: &[&str] = &[
    "amount", "value", "count", "number", "id", "name", "date", "type", "total", "num", "rate",
    "per",
];

/// The word that separates what is measured from what it is measured for: `revenue per
/// customer` is a measure of its own, however its parts are named.
const PER: &str = "per";

fn fold(word: &str) -> String {
    if DISTINCT.contains(&word) {
        word.to_owned()
    } else {
        text::concept(word).unwrap_or(word).to_owned()
    }
}

/// The words of a metric's name in order, each folded to its concept, with the qualifiers left
/// out, a count of something and a rate at the end (`number of orders` and `order count` are one
/// name; `churn rate` is not `churn`), and `per` kept where the name has it.
pub fn words(name: &str) -> Vec<String> {
    let mut found: Vec<String> = Vec::new();
    let (mut counts, mut rate, mut first) = (false, false, true);
    let lower = name.to_lowercase();
    let mut parts: Vec<String> = Vec::new();
    let mut chunk = String::new();
    for token in lower.split(|c: char| !c.is_alphanumeric()) {
        if token == PER {
            parts.push(std::mem::take(&mut chunk));
            parts.push(PER.to_owned());
        } else {
            chunk.push(' ');
            chunk.push_str(token);
        }
    }
    parts.push(chunk);
    for part in parts {
        if part == PER {
            found.push(part);
            continue;
        }
        for word in text::terms(&part) {
            let leading = std::mem::replace(&mut first, false);
            if MODIFIERS.contains(&word.as_str()) || (leading && LEADING.contains(&word.as_str())) {
                continue;
            }
            if RATES.contains(&word.as_str()) {
                rate = true;
                continue;
            }
            if word == "count" || word == "number" {
                counts = true;
                continue;
            }
            let folded = fold(&word);
            if !found.contains(&folded) {
                found.push(folded);
            }
        }
    }
    if counts {
        found.push("count".to_owned());
    }
    if rate {
        found.push("rate".to_owned());
    }
    found
}

/// The key of a metric's name: its [`words`] joined by a space, or nothing when they are all
/// generic (`amount`, `total`), which name no one metric.
pub fn key(name: &str) -> String {
    let found = words(name);
    if found.iter().all(|w| GENERIC.contains(&w.as_str())) {
        return String::new();
    }
    found.join(" ")
}

/// How a metric's name was matched to a concept.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum How {
    /// The same key.
    Exact,
    /// A concept whose words the name contains, ending in the same word (`customer churn` is a
    /// kind of `churn`).
    Head,
    /// A concept of the same words in another order.
    Similar,
}

impl How {
    pub fn label(self) -> &'static str {
        match self {
            How::Exact => "exact",
            How::Head => "head",
            How::Similar => "similar",
        }
    }
}

fn sorted(key: &str) -> Vec<&str> {
    let mut words: Vec<&str> = key.split(' ').collect();
    words.sort_unstable();
    words
}

/// The concept of `atlas` that `key` is, and how. A name of a rate that no concept is the rate of
/// is looked up again without `rate`, among the concepts that are mostly ratios.
fn lookup(atlas: &Atlas, key: &str, ratios_only: bool) -> Option<(usize, How)> {
    let usable = |at: usize| {
        let concept = &atlas.concepts[at];
        concept.usual() && (!ratios_only || concept.mostly_ratios())
    };
    if let Some(at) = atlas.concept(key).filter(|&at| usable(at)) {
        return Some((at, How::Exact));
    }
    let mine: Vec<&str> = key.split(' ').collect();
    let head = mine.last().copied().unwrap_or_default();
    // A measure per something is its own: it is not the measure, nor the something.
    if !mine.contains(&PER) && (head == "rate" || !GENERIC.contains(&head)) {
        let best = (0..atlas.concepts.len())
            .filter(|&at| usable(at))
            .filter(|&at| {
                let theirs: Vec<&str> = atlas.concepts[at].key.split(' ').collect();
                theirs.last().copied() == Some(head) && theirs.iter().all(|w| mine.contains(w))
            })
            .max_by_key(|&at| {
                (
                    atlas.concepts[at].key.split(' ').count(),
                    atlas.concepts[at].projects(),
                )
            });
        if let Some(at) = best {
            return Some((at, How::Head));
        }
    }
    let wanted = sorted(key);
    (0..atlas.concepts.len())
        .find(|&at| usable(at) && sorted(&atlas.concepts[at].key) == wanted)
        .map(|at| (at, How::Similar))
}

/// The concept of `atlas` that one of `names` is, the best way any of them matches, and how.
pub fn find(atlas: &Atlas, names: &[String]) -> Option<(usize, How)> {
    let keys: Vec<String> = names
        .iter()
        .map(|n| key(n))
        .filter(|k| !k.is_empty())
        .collect();
    for rank in [How::Exact, How::Head, How::Similar] {
        for k in &keys {
            if let Some(found) = lookup(atlas, k, false).filter(|f| f.1 == rank) {
                return Some(found);
            }
        }
    }
    for k in &keys {
        let bare = k.strip_suffix(" rate").filter(|b| !b.is_empty());
        if let Some(found) = bare.and_then(|b| lookup(atlas, b, true)) {
            return Some(found);
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn atlas_of(keys: &[(&str, &str)]) -> Atlas {
        let concepts: Vec<_> = keys
            .iter()
            .map(|(k, agg)| {
                json!({"k": k, "d": (0..3).map(|p| json!({"p": p, "a": agg})).collect::<Vec<_>>()})
            })
            .collect();
        let projects: Vec<_> = (0..3).map(|p| json!({"u": format!("u{p}")})).collect();
        Atlas::from_value(&json!({"projects": projects, "concepts": concepts})).unwrap()
    }

    fn atlas(keys: &[&str]) -> Atlas {
        atlas_of(&keys.iter().map(|k| (*k, "sum")).collect::<Vec<_>>())
    }

    fn found(atlas: &Atlas, name: &str) -> Option<(String, How)> {
        find(atlas, &[name.into()]).map(|(at, how)| (atlas.concepts[at].key.clone(), how))
    }

    #[test]
    fn a_count_of_something_is_one_name_however_it_is_worded() {
        assert_eq!(key("number of orders"), key("order count"));
        assert_eq!(key("Total Revenue"), key("revenue"));
        assert_eq!(key("churn rate"), "churn rate");
        assert_eq!(key("churn ratio"), key("churn rate"));
    }

    #[test]
    fn a_generic_name_names_no_metric() {
        assert_eq!(key("amount"), "");
        assert_eq!(key("Total"), "");
        assert_eq!(key("rate"), "");
    }

    #[test]
    fn synonyms_fold_to_one_concept() {
        assert_eq!(key("sales"), key("revenue"));
    }

    #[test]
    fn a_total_is_dropped_before_a_name_and_kept_after_it() {
        assert_ne!(key("order total"), key("total orders"));
        assert_eq!(key("total orders"), "order");
        assert_ne!(key("payment total"), key("total payments"));
        assert_eq!(key("total payments"), "payment");
        let atlas = atlas(&["order", "payment"]);
        assert_eq!(found(&atlas, "order total"), None);
        assert_eq!(found(&atlas, "payment total"), None);
        assert_eq!(found(&atlas, "total orders").unwrap().0, "order");
    }

    #[test]
    fn a_measure_per_something_is_neither_the_measure_nor_the_something() {
        assert_eq!(key("revenue per customer"), "revenue per customer");
        let atlas = atlas(&["customer", "revenue"]);
        assert_eq!(found(&atlas, "revenue per customer"), None);
        assert_eq!(found(&atlas, "revenue_per_customer"), None);
        assert_eq!(found(&atlas, "customer revenue").unwrap().0, "revenue");
    }

    #[test]
    fn a_margin_is_not_a_profit() {
        assert_ne!(key("gross margin"), key("gross profit"));
        assert_eq!(found(&atlas(&["gross profit"]), "gross margin"), None);
        assert_eq!(found(&atlas(&["gross margin"]), "gross profit"), None);
    }

    #[test]
    fn a_rate_is_not_the_amount_it_is_the_rate_of() {
        assert_eq!(found(&atlas(&["refund"]), "return rate"), None);
        assert_eq!(found(&atlas(&["refund"]), "refund rate"), None);
        let ratios = atlas_of(&[("refund", "ratio")]);
        assert_eq!(found(&ratios, "return rate").unwrap().0, "refund");
        assert_eq!(found(&ratios, "refund rate").unwrap().0, "refund");
    }

    #[test]
    fn matches_exactly_then_by_head_word_then_by_the_same_words() {
        let recurring = key("monthly recurring revenue");
        let atlas = atlas_of(&[
            ("churn rate", "ratio"),
            ("revenue", "sum"),
            ("order count", "count"),
            (&recurring, "sum"),
        ]);
        assert_eq!(found(&atlas, "Churn rate").unwrap().1, How::Exact);
        let (key, how) = found(&atlas, "customer churn rate").unwrap();
        assert_eq!((key.as_str(), how), ("churn rate", How::Head));
        let (key, how) = found(&atlas, "revenue recurring monthly").unwrap();
        assert_eq!((key, how), (recurring, How::Similar));
        assert!(found(&atlas, "inventory turns").is_none());
    }

    #[test]
    fn a_synonym_in_a_second_name_finds_the_concept() {
        let atlas = atlas(&["revenue"]);
        let found = find(&atlas, &["zzz".into(), "sales".into()]);
        assert_eq!(found.map(|f| f.1), Some(How::Exact));
    }
}

//! A project's metrics against the atlas: which concept each is, which variant its definition is,
//! how common that is, how it differs from the most common variant and which public projects
//! define it most nearly alike.

use std::collections::{BTreeSet, HashMap};

use serde_json::{Value, json};

use super::cluster::{Variant, belongs, variants};
use super::concept::find;
use super::diff::{describe, differences};
use super::model::{Atlas, Concept, Def, MIN_PROJECTS};

/// How many public projects are listed as nearest.
const NEAREST: usize = 3;
/// How many variants are listed.
const LISTED: usize = 5;
/// The least share of the projects the most common variant must have to be called the common
/// definition.
const MIN_COMMON: f64 = 0.4;

fn share(part: usize, whole: usize) -> f64 {
    if whole == 0 {
        0.0
    } else {
        // Per mille, so that the same number is the same in every build.
        (part as f64 * 1000.0 / whole as f64).round() / 1000.0
    }
}

/// Jaccard similarity of two definitions' features.
fn similarity(a: &BTreeSet<String>, b: &BTreeSet<String>) -> f64 {
    let both = a.intersection(b).count();
    let either = a.union(b).count();
    if either == 0 {
        1.0
    } else {
        both as f64 / either as f64
    }
}

fn variant_value(
    atlas: &Atlas,
    concept: &Concept,
    found: &[Variant],
    at: usize,
    total: usize,
) -> Value {
    let variant = &found[at];
    let rep = &concept.defs[variant.representative];
    let examples: Vec<Value> = variant
        .projects
        .iter()
        .take(3)
        .map(|&p| json!(atlas.projects[p as usize].url))
        .collect();
    json!({
        "id": at + 1,
        "projects": variant.projects.len(),
        "share": share(variant.projects.len(), total),
        "summary": describe(rep),
        "aggregation": rep.agg,
        "filters": rep.filters,
        "examples": examples,
    })
}

/// The value that most of `items` are, the first of the most common; `None` when none is known.
fn modal<'a, T: PartialEq + Clone + 'a>(items: impl Iterator<Item = &'a T>) -> Option<T> {
    let mut counts: Vec<(&T, usize)> = Vec::new();
    for item in items {
        match counts.iter_mut().find(|(seen, _)| *seen == item) {
            Some((_, n)) => *n += 1,
            None => counts.push((item, 1)),
        }
    }
    counts
        .iter()
        .rev()
        .max_by_key(|(_, n)| *n)
        .map(|(item, _)| (*item).clone())
}

fn mine(item: &Value) -> Def {
    Def::from_value(item)
}

fn one(atlas: &Atlas, item: &Value) -> Value {
    let name = item.get("name").and_then(Value::as_str).unwrap_or_default();
    let mut names: Vec<String> = item
        .get("names")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|n| n.as_str().map(str::to_owned))
                .collect()
        })
        .unwrap_or_default();
    if !names.iter().any(|n| n == name) {
        names.insert(0, name.to_owned());
    }
    let yours: Vec<Def> = item
        .get("definitions")
        .and_then(Value::as_array)
        .map(|a| a.iter().map(mine).collect())
        .unwrap_or_default();
    let Some((at, how)) = find(atlas, &names) else {
        return json!({"name": name, "column": item.get("column"), "matched": false});
    };
    let concept = &atlas.concepts[at];
    let Some(def) = yours.first() else {
        return json!({"name": name, "column": item.get("column"), "matched": false});
    };
    let found = variants(concept);
    let total = concept.projects();
    let own = belongs(concept, &found, def);
    let members: Vec<&Def> = found[0].members.iter().map(|&m| &concept.defs[m]).collect();
    // A definition is the one most projects give only when they are enough of them to be called
    // usual: below that, there is no common definition to differ from.
    let no_common = share(found[0].projects.len(), total) < MIN_COMMON;
    // What the variant's members share is its structure; their grain and joins are where each
    // sits in its project, so the most usual of each stands for them, and a grain or join that
    // any member has is no difference.
    let mut common = concept.defs[found[0].representative].clone();
    common.grain = modal(members.iter().filter_map(|d| d.grain.as_ref()));
    common.joins = modal(members.iter().map(|d| &d.joins)).unwrap_or_default();
    // The same formula is told only of a definition in a variant it is told to be in.
    let identical = own.is_some_and(|v| {
        !def.whole.is_empty()
            && found[v]
                .members
                .iter()
                .any(|&m| concept.defs[m].whole == def.whole)
    });
    let with = |condition: &str| {
        concept
            .defs
            .iter()
            .filter(|d| d.filters.iter().any(|f| f == condition))
            .map(|d| d.project)
            .collect::<BTreeSet<_>>()
            .len()
    };
    // The conditions of yours that no project has, told even where there is no common definition.
    let unique: Vec<&String> = def.filters.iter().filter(|f| with(f) == 0).collect();
    let mut told = Vec::new();
    for diff in differences(def, &common).into_iter().filter(|_| !no_common) {
        let usual = match diff.kind {
            "grain" => members.iter().any(|m| m.grain == def.grain),
            "join" => members.iter().any(|m| m.joins == def.joins),
            _ => false,
        };
        if !usual {
            let counted = diff.condition.as_deref().map(|c| (with(c), total));
            told.push(diff.to_value(counted));
        }
    }
    let mut tokens: HashMap<usize, BTreeSet<String>> = HashMap::new();
    let mine_tokens = def.tokens();
    let mut best: HashMap<u32, (f64, usize)> = HashMap::new();
    for (index, d) in concept.defs.iter().enumerate() {
        let tokens = tokens.entry(index).or_insert_with(|| d.tokens());
        let score = similarity(&mine_tokens, tokens);
        let entry = best.entry(d.project).or_insert((-1.0, index));
        if score > entry.0 {
            *entry = (score, index);
        }
    }
    let mut ranked: Vec<(u32, f64, usize)> =
        best.into_iter().map(|(p, (s, i))| (p, s, i)).collect();
    ranked.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
    let nearest: Vec<Value> = ranked
        .iter()
        .take(NEAREST)
        .map(|&(p, score, index)| {
            let source = &atlas.projects[p as usize];
            let d = &concept.defs[index];
            json!({
                "url": source.url,
                "licence": source.licence,
                "commit": source.commit,
                "directory": source.directory,
                "name": d.name,
                "summary": describe(d),
                "similarity": (score * 1000.0).round() / 1000.0,
                "same_formula": !def.whole.is_empty() && d.whole == def.whole,
            })
        })
        .collect();
    let variants_listed: Vec<Value> = (0..found.len().min(LISTED))
        .map(|v| variant_value(atlas, concept, &found, v, total))
        .collect();
    json!({
        "name": name,
        "column": item.get("column"),
        "matched": true,
        "concept": concept.key,
        "matched_by": how.label(),
        "no_common": no_common,
        "projects": total,
        "definitions": concept.defs.len(),
        "variant_count": found.len(),
        "yours": {
            "summary": describe(def),
            "variant": own.map(|v| v + 1),
            "projects": own.map_or(0, |v| found[v].projects.len()),
            "share": own.map_or(0.0, |v| share(found[v].projects.len(), total)),
            "identical_formula": identical,
            "unique_filters": unique,
        },
        "variants": variants_listed,
        "differences": told,
        "nearest": nearest,
    })
}

/// The benchmark of `request` (`{"metrics": [{"name", "names", "definitions"}]}`) against `atlas`.
pub fn benchmark(atlas: &Atlas, request: &Value) -> Value {
    let metrics: Vec<Value> = request
        .get("metrics")
        .and_then(Value::as_array)
        .map(|items| items.iter().map(|m| one(atlas, m)).collect())
        .unwrap_or_default();
    json!({
        "atlas": {
            "built": atlas.built,
            "projects": atlas.projects.len(),
            "min_projects": MIN_PROJECTS,
            "concepts": atlas.concepts.len(),
            "definitions": atlas.definitions(),
        },
        "metrics": metrics,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn atlas() -> Atlas {
        let churn = |p: u32, filters: Vec<&str>, den: &str| {
            json!({"p": p, "n": "churn rate", "a": "ratio", "num": "count_distinct", "den": den,
                   "no": "subscription", "do": "subscription", "x": true, "f": filters, "i": format!("{p}{den}")})
        };
        Atlas::from_value(&json!({
            "projects": (0..4).map(|p| json!({"u": format!("https://github.com/o/r{p}"), "c": "abc", "l": "MIT", "d": ""})).collect::<Vec<_>>(),
            "concepts": [{"k": "churn", "d": [
                churn(0, vec![], "count_distinct"),
                churn(1, vec![], "count_distinct"),
                churn(2, vec![], "count_distinct"),
                churn(3, vec!["status != paused"], "count_distinct"),
            ]}]
        }))
        .unwrap()
    }

    fn yours(filters: Vec<&str>) -> Value {
        json!({"metrics": [{"name": "Churn rate", "definitions": [
            {"n": "Churn rate", "a": "ratio", "num": "count_distinct", "den": "count_distinct",
             "no": "customer", "do": "customer", "x": true, "f": filters}
        ]}]})
    }

    #[test]
    fn a_definition_of_the_common_variant_differs_in_nothing() {
        let found = benchmark(&atlas(), &yours(vec![]));
        let m = &found["metrics"][0];
        assert_eq!(m["concept"], "churn");
        assert_eq!(m["projects"], 4);
        assert_eq!(m["yours"]["variant"], 1);
        assert_eq!(m["yours"]["share"], 0.75);
        assert_eq!(m["differences"].as_array().unwrap().len(), 0);
    }

    #[test]
    fn an_added_filter_is_told_with_how_many_projects_have_it() {
        let found = benchmark(&atlas(), &yours(vec!["status != paused"]));
        let m = &found["metrics"][0];
        assert_eq!(m["yours"]["variant"], 2);
        let diff = &m["differences"][0];
        assert_eq!(diff["kind"], "filter");
        assert_eq!(diff["side"], "yours");
        assert_eq!(
            (diff["projects_with"].as_u64(), diff["projects_of"].as_u64()),
            (Some(1), Some(4))
        );
        assert_eq!(m["nearest"][0]["url"], "https://github.com/o/r3");
    }

    #[test]
    fn a_definition_no_project_has_belongs_to_no_variant() {
        let found = benchmark(&atlas(), &yours(vec!["plan = pro", "status != paused"]));
        let m = &found["metrics"][0];
        assert!(m["yours"]["variant"].is_null());
        assert_eq!(m["yours"]["projects"], 0);
        assert!(!m["differences"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_grain_some_project_of_the_common_variant_has_is_no_difference() {
        let atlas = Atlas::from_value(&json!({
            "projects": (0..3).map(|p| json!({"u": format!("u{p}"), "c": "c", "l": "MIT", "d": ""})).collect::<Vec<_>>(),
            "concepts": [{"k": "revenue", "d": [
                {"p": 0, "a": "sum", "num": "sum", "g": ["order"]},
                {"p": 1, "a": "sum", "num": "sum", "g": ["order"]},
                {"p": 2, "a": "sum", "num": "sum", "g": ["customer"]},
            ]}]
        }))
        .unwrap();
        let ask = |grain: &str| {
            let request = json!({"metrics": [{"name": "revenue", "definitions": [
                {"a": "sum", "num": "sum", "g": [grain]}]}]});
            benchmark(&atlas, &request)["metrics"][0]["differences"].clone()
        };
        assert_eq!(ask("customer").as_array().unwrap().len(), 0);
        assert_eq!(ask("order").as_array().unwrap().len(), 0);
        assert_eq!(ask("day")[0]["kind"], "grain");
    }

    #[test]
    fn without_a_usual_variant_there_is_no_common_definition_to_differ_from() {
        // Five projects, five ways: none has a share of 40%.
        let rows: Vec<Value> = ["sum", "avg", "min", "max", "median"]
            .iter()
            .enumerate()
            .map(|(p, agg)| json!({"p": p, "a": agg, "num": agg}))
            .collect();
        let atlas = Atlas::from_value(&json!({
            "projects": (0..5).map(|p| json!({"u": format!("u{p}"), "c": "c", "l": "MIT", "d": ""})).collect::<Vec<_>>(),
            "concepts": [{"k": "revenue", "d": rows}]
        }))
        .unwrap();
        let request = json!({"metrics": [{"name": "revenue", "definitions": [{"a": "count", "num": "count"}]}]});
        let m = &benchmark(&atlas, &request)["metrics"][0];
        assert_eq!(m["no_common"], true);
        assert!(m["differences"].as_array().unwrap().is_empty());
        assert_eq!(m["matched"], true);
    }

    #[test]
    fn a_condition_no_project_has_is_told_even_without_a_common_definition() {
        let rows: Vec<Value> = ["sum", "avg", "min", "max", "median"]
            .iter()
            .enumerate()
            .map(|(p, agg)| json!({"p": p, "a": agg, "num": agg}))
            .collect();
        let atlas = Atlas::from_value(&json!({
            "projects": (0..5).map(|p| json!({"u": format!("u{p}")})).collect::<Vec<_>>(),
            "concepts": [{"k": "revenue", "d": rows}]
        }))
        .unwrap();
        let request = json!({"metrics": [{"name": "revenue", "definitions": [
            {"a": "sum", "num": "sum", "f": ["plan = pro"]}]}]});
        let m = &benchmark(&atlas, &request)["metrics"][0];
        assert_eq!(m["no_common"], true);
        assert_eq!(m["yours"]["unique_filters"], json!(["plan = pro"]));
    }

    #[test]
    fn a_unknown_grain_is_told_of_nothing() {
        let atlas = Atlas::from_value(&json!({
            "projects": (0..3).map(|p| json!({"u": format!("u{p}"), "c": "c", "l": "MIT", "d": ""})).collect::<Vec<_>>(),
            "concepts": [{"k": "revenue", "d": (0..3).map(|p| json!({"p": p, "a": "sum", "num": "sum", "g": ["order"]})).collect::<Vec<_>>()}]
        }))
        .unwrap();
        let request = json!({"metrics": [{"name": "revenue", "definitions": [{"a": "sum", "num": "sum", "g": null}]}]});
        let m = &benchmark(&atlas, &request)["metrics"][0];
        assert!(m["differences"].as_array().unwrap().is_empty());
    }

    #[test]
    fn a_definition_in_the_common_variant_differs_in_nothing_whatever_it_is() {
        // Every definition of a concept, asked as yours: when it is the most common variant, it
        // differs from it in nothing, and when it differs in a filter it is not that variant.
        let defs = [
            (vec![], "a"),
            (vec![], "b"),
            (vec!["status != paused"], "a"),
            (vec![], "a"),
        ];
        let rows: Vec<Value> = defs
            .iter()
            .enumerate()
            .map(|(p, (f, i))| json!({"p": p, "a": "sum", "num": "sum", "f": f, "i": i}))
            .collect();
        let atlas = Atlas::from_value(&json!({
            "projects": (0..4).map(|p| json!({"u": format!("u{p}"), "c": "c", "l": "MIT", "d": ""})).collect::<Vec<_>>(),
            "concepts": [{"k": "revenue", "d": rows}]
        }))
        .unwrap();
        for (filters, whole) in &defs {
            let request = json!({"metrics": [{"name": "revenue", "definitions": [
                {"a": "sum", "num": "sum", "f": filters, "i": whole}]}]});
            let m = &benchmark(&atlas, &request)["metrics"][0];
            let told = m["differences"].as_array().unwrap().len();
            assert_eq!(
                m["yours"]["variant"] == 1,
                told == 0,
                "{filters:?} {whole}: {m}"
            );
        }
    }

    #[test]
    fn a_metric_the_atlas_lacks_is_not_matched() {
        let request =
            json!({"metrics": [{"name": "inventory turns", "definitions": [{"a": "sum"}]}]});
        assert_eq!(
            benchmark(&atlas(), &request)["metrics"][0]["matched"],
            false
        );
    }
}

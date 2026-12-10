//! How one definition differs from another, in the words `konstruct conflicts` uses: a
//! `filter`, a `join`, an `aggregation`, a `formula` (here with a facet: the denominator, whether
//! values are counted distinct, how NULL is handled), a `source` and a `grain`.

use serde_json::{Value, json};

use super::model::Def;

/// One way two definitions differ.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Diff {
    pub kind: &'static str,
    /// What of the formula or the filters it is, where the kind is not enough.
    pub facet: &'static str,
    pub detail: String,
    /// Who has it: `yours` when only the definition compared has it, `common` when only the one
    /// it is compared with does.
    pub side: &'static str,
    /// For a filter, the condition itself, to look up how many projects have it.
    pub condition: Option<String>,
}

impl Diff {
    fn new(kind: &'static str, facet: &'static str, side: &'static str, detail: String) -> Diff {
        Diff {
            kind,
            facet,
            detail,
            side,
            condition: None,
        }
    }

    pub fn to_value(&self, with: Option<(usize, usize)>) -> Value {
        let mut found = json!({
            "kind": self.kind,
            "detail": self.detail,
            "side": self.side,
        });
        if !self.facet.is_empty() {
            found["facet"] = json!(self.facet);
        }
        if let Some(condition) = &self.condition {
            found["condition"] = json!(condition);
        }
        if let Some((projects, of)) = with {
            found["projects_with"] = json!(projects);
            found["projects_of"] = json!(of);
        }
        found
    }
}

fn base(shape: &str) -> &str {
    shape.strip_suffix("_distinct").unwrap_or(shape)
}

fn aggregate(shape: &str) -> &str {
    match shape {
        "sum" => "a sum",
        "count" => "a count",
        "count_distinct" => "a count of distinct values",
        "avg" => "an average",
        "min" => "a minimum",
        "max" => "a maximum",
        "median" => "a median",
        "count_if" => "a conditional count",
        "sum_distinct" => "a sum of distinct values",
        "" => "nothing",
        _ => "another aggregate",
    }
}

fn operand(words: &str) -> String {
    match words {
        "" => String::new(),
        "*" => " of rows".to_owned(),
        w => format!(" of {}", w.replace('_', " ")),
    }
}

/// A definition in a sentence.
pub fn describe(def: &Def) -> String {
    let mut text = match def.agg.as_str() {
        "none" => "a column, not aggregated".to_owned(),
        "ratio" => format!(
            "{}{} divided by {}{}",
            aggregate(&def.num),
            operand(&def.num_of),
            aggregate(&def.den),
            operand(&def.den_of)
        ),
        "compound" => format!(
            "several aggregates ({}) combined",
            def.num.replace('+', ", ")
        ),
        _ => format!("{}{}", aggregate(&def.num), operand(&def.num_of)),
    };
    if !def.filters.is_empty() {
        text += &format!("; only where {}", def.filters.join(" and "));
    }
    if !def.nulls.is_empty() {
        text += &format!("; NULL: {}", def.nulls.join(", ").replace('_', " "));
    }
    text
}

fn listed(items: &[String]) -> String {
    if items.is_empty() {
        "none".to_owned()
    } else {
        items.join(", ")
    }
}

/// How `yours` differs from `common`: a condition one has and the other lacks, another
/// aggregation, a ratio with another denominator or none, distinct values counted or not, NULLs
/// handled differently, another grain, other joins.
pub fn differences(yours: &Def, common: &Def) -> Vec<Diff> {
    let mut found = Vec::new();
    let ratios = (yours.agg == "ratio", common.agg == "ratio");
    if ratios.0 != ratios.1 {
        let (side, label) = if ratios.0 {
            ("yours", "yours divides by")
        } else {
            ("common", "the most common definition divides by")
        };
        let ratio = if ratios.0 { yours } else { common };
        let detail = format!(
            "{label} {}{}; {} does not divide",
            aggregate(&ratio.den),
            operand(&ratio.den_of),
            if ratios.0 {
                "the most common definition"
            } else {
                "yours"
            }
        );
        found.push(Diff::new("formula", "denominator", side, detail));
    } else if ratios.0 {
        if yours.den != common.den {
            found.push(Diff::new(
                "formula",
                "denominator",
                "yours",
                format!(
                    "yours divides by {}{}; the most common divides by {}{}",
                    aggregate(&yours.den),
                    operand(&yours.den_of),
                    aggregate(&common.den),
                    operand(&common.den_of)
                ),
            ));
        }
        if base(&yours.num) != base(&common.num) {
            found.push(Diff::new(
                "formula",
                "numerator",
                "yours",
                format!(
                    "yours divides {}; the most common divides {}",
                    aggregate(&yours.num),
                    aggregate(&common.num)
                ),
            ));
        }
    }
    let shapes = |a: &Def, b: &Def| {
        a.agg != "ratio"
            && b.agg != "ratio"
            && (base(&a.agg) != base(&b.agg) || base(&a.num) != base(&b.num))
    };
    if shapes(yours, common) {
        found.push(Diff::new(
            "aggregation",
            "",
            "yours",
            format!(
                "{} against {} in the most common definition",
                aggregate(if yours.agg == "none" { "" } else { &yours.num })
                    .replace("nothing", "no aggregate"),
                aggregate(if common.agg == "none" {
                    ""
                } else {
                    &common.num
                })
                .replace("nothing", "no aggregate")
            ),
        ));
    }
    if yours.distinct != common.distinct {
        found.push(Diff::new(
            "formula",
            "distinct",
            "yours",
            if yours.distinct {
                "yours counts distinct values; the most common counts every row".to_owned()
            } else {
                "yours counts every row; the most common counts distinct values".to_owned()
            },
        ));
    }
    for filter in yours.filters.iter().filter(|f| !common.filters.contains(f)) {
        let mut diff = Diff::new(
            "filter",
            "",
            "yours",
            format!("yours keeps only where {filter}"),
        );
        diff.condition = Some(filter.clone());
        found.push(diff);
    }
    for filter in common.filters.iter().filter(|f| !yours.filters.contains(f)) {
        let mut diff = Diff::new(
            "filter",
            "",
            "common",
            format!("the most common definition keeps only where {filter}; yours does not"),
        );
        diff.condition = Some(filter.clone());
        found.push(diff);
    }
    if yours.nulls != common.nulls {
        found.push(Diff::new(
            "formula",
            "nulls",
            "yours",
            format!(
                "NULL handling: yours {}; the most common {}",
                listed(&yours.nulls).replace('_', " "),
                listed(&common.nulls).replace('_', " ")
            ),
        ));
    }
    // A grain Konstruct could not infer is not a grain of nothing: nothing is told of it.
    if let (Some(theirs), Some(mine)) = (&common.grain, &yours.grain)
        && theirs != mine
    {
        found.push(Diff::new(
            "grain",
            "",
            "yours",
            format!(
                "grain: yours per {}; the most common per {}",
                mine.join(" and "),
                theirs.join(" and ")
            ),
        ));
    }
    if yours.joins != common.joins {
        found.push(Diff::new(
            "join",
            "",
            "yours",
            format!(
                "joins: yours {}; the most common {}",
                listed(&yours.joins),
                listed(&common.joins)
            ),
        ));
    }
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    fn def(agg: &str, filters: &[&str]) -> Def {
        Def {
            agg: agg.into(),
            num: agg.into(),
            filters: filters.iter().map(|f| (*f).to_owned()).collect(),
            ..Def::default()
        }
    }

    fn ratio(den: &str, den_of: &str) -> Def {
        Def {
            agg: "ratio".into(),
            num: "count_distinct".into(),
            den: den.into(),
            den_of: den_of.into(),
            ..Def::default()
        }
    }

    #[test]
    fn a_filter_only_yours_has_and_one_only_the_common_has_are_told_apart() {
        let found = differences(
            &def("sum", &["status != paused"]),
            &def("sum", &["deleted = false"]),
        );
        let sides: Vec<_> = found.iter().map(|d| (d.kind, d.side)).collect();
        assert_eq!(sides, [("filter", "yours"), ("filter", "common")]);
        assert_eq!(found[0].condition.as_deref(), Some("status != paused"));
    }

    #[test]
    fn a_missing_denominator_is_a_denominator_difference() {
        let found = differences(&def("count", &[]), &ratio("count", "subscription"));
        assert!(
            found
                .iter()
                .any(|d| d.facet == "denominator" && d.side == "common")
        );
    }

    #[test]
    fn another_denominator_is_one_difference() {
        let found = differences(
            &ratio("count_distinct", "customer"),
            &ratio("count", "subscription"),
        );
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].facet, "denominator");
    }

    #[test]
    fn distinct_counting_is_not_another_aggregation() {
        let mut yours = def("count_distinct", &[]);
        yours.distinct = true;
        let found = differences(&yours, &def("count", &[]));
        let kinds: Vec<_> = found.iter().map(|d| (d.kind, d.facet)).collect();
        assert_eq!(kinds, [("formula", "distinct")]);
    }

    #[test]
    fn another_aggregate_is_an_aggregation_difference() {
        let found = differences(&def("avg", &[]), &def("sum", &[]));
        assert_eq!(found[0].kind, "aggregation");
    }

    #[test]
    fn null_handling_grain_and_joins_are_told() {
        let mut yours = def("sum", &[]);
        yours.nulls = vec!["coalesce".into()];
        yours.grain = Some(vec!["order".into()]);
        yours.joins = vec!["left".into()];
        let mut common = def("sum", &[]);
        common.grain = Some(vec!["customer".into()]);
        let kinds: Vec<_> = differences(&yours, &common)
            .iter()
            .map(|d| (d.kind, d.facet))
            .collect();
        assert_eq!(kinds, [("formula", "nulls"), ("grain", ""), ("join", "")]);
    }

    #[test]
    fn an_unknown_grain_is_no_grain_difference() {
        let mut known = def("sum", &[]);
        known.grain = Some(vec!["order".into()]);
        assert!(differences(&def("sum", &[]), &known).is_empty());
        assert!(differences(&known, &def("sum", &[])).is_empty());
    }

    #[test]
    fn the_same_definition_differs_in_nothing() {
        assert!(differences(&def("sum", &["a = 1"]), &def("sum", &["a = 1"])).is_empty());
    }

    #[test]
    fn a_definition_is_described_in_a_sentence() {
        let mut churn = ratio("count", "subscription");
        churn.num_of = "subscription".into();
        churn.filters = vec!["status != paused".into()];
        assert_eq!(
            describe(&churn),
            "a count of distinct values of subscription divided by a count of subscription; only where status != paused"
        );
    }
}

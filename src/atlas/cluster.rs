//! The variants of a concept: its definitions grouped by what they compute.

use std::collections::{BTreeSet, HashMap};

use super::model::{Concept, Def};

/// Definitions that compute one thing.
#[derive(Clone, Debug)]
pub struct Variant {
    /// Indexes into the concept's definitions.
    pub members: Vec<usize>,
    /// The projects that define it this way.
    pub projects: BTreeSet<u32>,
    /// The member that stands for it: the first. Every member has its structure.
    pub representative: usize,
}

/// The variants of `concept`, the most common (defined by the most projects) first, then the one
/// whose structure sorts first. Two definitions are one variant when they have the same structure
/// ([`Def::signature`]) and only then, so that what a variant is and how a definition differs from
/// it are one question. The formula's fingerprint says whether two definitions are the same
/// formula, which is told of a definition beside its variant and not used to make one.
pub fn variants(concept: &Concept) -> Vec<Variant> {
    let defs = &concept.defs;
    let mut groups: HashMap<String, Vec<usize>> = HashMap::new();
    for (at, def) in defs.iter().enumerate() {
        groups.entry(def.signature()).or_default().push(at);
    }
    let mut found: Vec<(String, Variant)> = groups
        .into_iter()
        .map(|(signature, members)| {
            let representative = members[0];
            let variant = Variant {
                projects: members.iter().map(|&m| defs[m].project).collect(),
                members,
                representative,
            };
            (signature, variant)
        })
        .collect();
    found.sort_by(|a, b| {
        b.1.projects
            .len()
            .cmp(&a.1.projects.len())
            .then_with(|| a.0.cmp(&b.0))
    });
    found.into_iter().map(|(_, v)| v).collect()
}

/// The variant a definition belongs to: the one with its structure.
pub fn belongs(concept: &Concept, found: &[Variant], yours: &Def) -> Option<usize> {
    let signature = yours.signature();
    found
        .iter()
        .position(|v| concept.defs[v.representative].signature() == signature)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn def(project: u32, agg: &str, filters: &[&str], whole: &str) -> Def {
        Def {
            project,
            agg: agg.into(),
            num: agg.into(),
            filters: filters.iter().map(|f| (*f).to_owned()).collect(),
            whole: whole.into(),
            ..Def::default()
        }
    }

    fn concept(defs: Vec<Def>) -> Concept {
        Concept {
            key: "churn".into(),
            defs,
        }
    }

    #[test]
    fn definitions_of_one_structure_are_one_variant_and_count_projects_once() {
        let c = concept(vec![
            def(0, "sum", &[], "a"),
            def(0, "sum", &[], "b"),
            def(1, "sum", &[], "c"),
            def(2, "count", &[], "d"),
        ]);
        let found = variants(&c);
        assert_eq!(found.len(), 2);
        assert_eq!(found[0].projects.len(), 2);
        assert_eq!(found[0].members.len(), 3);
    }

    #[test]
    fn a_condition_makes_another_variant() {
        let c = concept(vec![
            def(0, "sum", &["status != paused"], "a"),
            def(1, "sum", &[], "b"),
            def(2, "sum", &[], "c"),
        ]);
        let found = variants(&c);
        assert_eq!(found.len(), 2);
        assert!(
            found[0]
                .members
                .iter()
                .all(|&m| c.defs[m].filters.is_empty())
        );
    }

    #[test]
    fn the_same_formula_does_not_join_definitions_of_other_structure() {
        let c = concept(vec![
            def(0, "sum", &[], "same"),
            def(1, "count", &["x = 1"], "same"),
        ]);
        assert_eq!(variants(&c).len(), 2);
    }

    #[test]
    fn a_definition_belongs_to_the_variant_with_its_structure() {
        let c = concept(vec![
            def(0, "sum", &[], "a"),
            def(1, "sum", &[], "a"),
            def(2, "count", &[], "d"),
        ]);
        let found = variants(&c);
        assert_eq!(belongs(&c, &found, &def(9, "count", &[], "z")), Some(1));
        assert_eq!(belongs(&c, &found, &def(9, "avg", &[], "z")), None);
    }
}

//! Which of the columns a build read implement a term: the ones whose formula is the term's
//! (found by meaning, whatever they are called), the ones the term is bound to, and the ones
//! that only look like it.
//!
//! The formulas are compared by the identity test, which Python runs; this takes the
//! fingerprints it gave (equal for formulas that compute the same thing) and says what each
//! candidate is.

/// What the term is now: its formula's fingerprint, the relation its rows come from, the
/// fingerprints of the conditions its definition holds, and the names it goes by.
#[derive(Clone, Debug)]
pub struct Reference {
    pub fingerprint: String,
    pub relation: String,
    pub predicates: Vec<String>,
    pub names: Vec<String>,
}

#[derive(Clone, Debug)]
pub struct Candidate {
    pub id: String,
    pub name: String,
    pub fingerprint: String,
    pub relation: String,
    /// Whether the term names it among its columns.
    pub bound: bool,
    pub predicates: Vec<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum By {
    Binding,
    Meaning,
    Both,
}

impl By {
    pub fn as_str(self) -> &'static str {
        match self {
            By::Binding => "binding",
            By::Meaning => "meaning",
            By::Both => "both",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Class {
    /// It computes the term, found by `by`; `renamed` when it is not called by a name of the
    /// term, which only its formula showed.
    Implementation {
        by: By,
        renamed: bool,
    },
    /// The term names it, but its formula is not the term's.
    BoundDiffers,
    /// It holds a condition of the term's definition but computes something else.
    Similar,
    Unrelated,
}

/// A name with everything but letters and digits left out, in lower case, so that
/// `active_customers` and `Active customers` are one name.
pub fn normal(name: &str) -> String {
    name.chars()
        .filter(char::is_ascii_alphanumeric)
        .map(|c| c.to_ascii_lowercase())
        .collect()
}

pub fn classify(reference: &Reference, candidate: &Candidate) -> Class {
    let same =
        candidate.fingerprint == reference.fingerprint && candidate.relation == reference.relation;
    match (same, candidate.bound) {
        (true, bound) => {
            let known = reference
                .names
                .iter()
                .any(|n| normal(n) == normal(&candidate.name));
            Class::Implementation {
                by: if bound { By::Both } else { By::Meaning },
                renamed: !bound && !known,
            }
        }
        (false, true) => Class::BoundDiffers,
        (false, false) => {
            if candidate
                .predicates
                .iter()
                .any(|p| reference.predicates.contains(p))
            {
                Class::Similar
            } else {
                Class::Unrelated
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reference() -> Reference {
        Reference {
            fingerprint: "f1".into(),
            relation: "raw.orders".into(),
            predicates: vec!["p90".into()],
            names: vec!["Active customers".into(), "active users".into()],
        }
    }

    fn candidate(name: &str, fingerprint: &str, bound: bool, predicates: &[&str]) -> Candidate {
        Candidate {
            id: name.into(),
            name: name.into(),
            fingerprint: fingerprint.into(),
            relation: "raw.orders".into(),
            bound,
            predicates: predicates.iter().map(|p| p.to_string()).collect(),
        }
    }

    #[test]
    fn the_same_formula_under_another_name_is_found_by_meaning() {
        assert_eq!(
            classify(
                &reference(),
                &candidate("active_users_90d", "f1", false, &["p90"])
            ),
            Class::Implementation {
                by: By::Meaning,
                renamed: true
            }
        );
    }

    #[test]
    fn a_name_of_the_term_is_not_a_rename() {
        assert_eq!(
            classify(
                &reference(),
                &candidate("active_customers", "f1", false, &[])
            ),
            Class::Implementation {
                by: By::Meaning,
                renamed: false
            }
        );
    }

    #[test]
    fn bound_and_the_same_is_found_both_ways() {
        assert_eq!(
            classify(&reference(), &candidate("anything", "f1", true, &[])),
            Class::Implementation {
                by: By::Both,
                renamed: false
            }
        );
    }

    #[test]
    fn a_bound_column_with_another_formula_is_not_taken_for_the_term() {
        assert_eq!(
            classify(&reference(), &candidate("x", "f2", true, &["p90"])),
            Class::BoundDiffers
        );
    }

    #[test]
    fn a_shared_condition_with_another_formula_is_similar_only() {
        assert_eq!(
            classify(
                &reference(),
                &candidate("recent_orders", "f2", false, &["p90"])
            ),
            Class::Similar
        );
        assert_eq!(
            classify(&reference(), &candidate("other", "f2", false, &["p60"])),
            Class::Unrelated
        );
    }

    #[test]
    fn the_same_formula_over_other_rows_is_not_the_term() {
        let mut other = candidate("a", "f1", false, &["p90"]);
        other.relation = "raw.sessions".into();
        assert_eq!(classify(&reference(), &other), Class::Similar);
    }
}

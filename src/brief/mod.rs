//! The business terms a question needs: those it names, what they are built from, and what
//! hiding a term hides.
//!
//! A term is asked for when the question names it or its acronym, or when search finds it by
//! meaning. It comes with every term it is built from, so that its definition can be read down to
//! the columns. A hidden term is shown nowhere, nor is any term reached only through it, and the
//! formula of every term built from it is kept back, since a formula would give it away.

use std::collections::VecDeque;

#[cfg(feature = "python")]
pub(crate) mod python;

use crate::search::{self, STOPWORDS};
use crate::words::Words;

/// The shortest alias, in letters, that a question can name a term by. Two letters are as often a
/// word as an acronym.
const SHORTEST_ALIAS: usize = 3;

/// What a plan holds, as term numbers.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Plan {
    /// The terms the question asks for: those it names, in the order it names them, then those
    /// search found, best first.
    pub asked: Vec<u32>,
    /// Of those, the terms the question names, in the order it names them.
    pub named: Vec<u32>,
    /// Every term to show: the asked terms, then what each is built from, nearest first.
    pub shown: Vec<u32>,
    /// For each term, whether it is built from a hidden term, so that its formula is kept back.
    pub built_from_hidden: Vec<bool>,
}

/// How a name is spoken of, best first.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Rank {
    /// The name as it is written, or a synonym.
    Name,
    /// What a trailing parenthesised group gives, and the name without it.
    Part,
    /// The initials of the name's words.
    Initials,
}

/// The words of `name` (in lower case) and the other ways it is spoken of: the words of a trailing
/// parenthesised group, the acronym it gives, on their own, and the name without it, and the
/// initials of its words.
fn aliases(words: &mut Words, name: &str) -> Vec<(Rank, Vec<String>)> {
    let tokens = |words: &mut Words, text: &str| -> Vec<String> {
        words.of(text).map(str::to_owned).collect()
    };
    let name = name.trim_end();
    let mut found = vec![(Rank::Name, tokens(words, name))];
    if let Some(open) = name.strip_suffix(')').and_then(|rest| rest.rfind('(')) {
        found.push((Rank::Part, tokens(words, &name[..open])));
        found.push((Rank::Part, tokens(words, &name[open + 1..name.len() - 1])));
    }
    found.extend(
        search::initials(words, name)
            .into_iter()
            .map(|acronym| (Rank::Initials, vec![acronym])),
    );
    found
}

/// Whether the words of `alias` stand in a row in `question` at `at`, each as it is or in the
/// plural, as search forms plurals.
fn stands_at(question: &[&str], alias: &[String], at: usize) -> bool {
    question.get(at..at + alias.len()).is_some_and(|row| {
        row.iter().zip(alias).all(|(q, a)| {
            q == a || search::forms(q).contains(&a.as_str()) || search::forms(a).contains(q)
        })
    })
}

/// The term that `wanted` (in lower case) is the name of: a term's name or synonym, what a
/// trailing parenthesised group of one gives (and the name without it), or the initials of its
/// words, the best of those first and then the lowest term number. `names` is as for
/// [`mentioned`]. Unlike a question, `wanted` may be as short as it likes.
pub fn find(wanted: &str, names: &[Vec<&str>]) -> Option<u32> {
    let mut words = Words::default();
    let wanted: Vec<String> = words.of(wanted).map(str::to_owned).collect();
    if wanted.is_empty() {
        return None;
    }
    let mut best: Option<(Rank, usize)> = None;
    for (term, term_names) in names.iter().enumerate() {
        for name in term_names {
            for (rank, alias) in aliases(&mut words, name) {
                if alias == wanted && best.is_none_or(|b| (rank, term) < b) {
                    best = Some((rank, term));
                }
            }
        }
    }
    best.map(|(_, term)| crate::graph::ordinal(term))
}

/// The terms `question` (in lower case) names, in the order it names them. `names` holds, for
/// each term, its name and synonyms (in lower case). A term is named by one of them, by what a
/// trailing parenthesised group of a name gives, or by the initials of a name's words.
pub fn mentioned(question: &str, names: &[Vec<&str>]) -> Vec<u32> {
    let mut words = Words::default();
    let question: Vec<&str> = words.of(question).collect();
    let mut found: Vec<(usize, usize, u32)> = Vec::new();
    for (term, term_names) in names.iter().enumerate() {
        let mut first: Option<(usize, usize)> = None;
        for name in term_names {
            for (_, alias) in aliases(&mut words, name) {
                if alias.iter().map(String::len).sum::<usize>() < SHORTEST_ALIAS
                    || alias
                        .iter()
                        .all(|w| STOPWORDS.binary_search(&w.as_str()).is_ok())
                {
                    continue;
                }
                // The earliest place it is named, and of the aliases the longest.
                if let Some(at) = (0..question.len()).find(|&at| stands_at(&question, &alias, at)) {
                    let here = (at, usize::MAX - alias.len());
                    first = Some(first.map_or(here, |best| best.min(here)));
                }
            }
        }
        if let Some((at, longest)) = first {
            found.push((at, longest, crate::graph::ordinal(term)));
        }
    }
    found.sort_unstable();
    found.into_iter().map(|(_, _, term)| term).collect()
}

/// Every term reachable from `roots` through `deps` (`deps[t]` is what `t` is built from), the
/// roots first in the order given and then each layer in turn, a term in the order its builder
/// lists it. A term in `stop` is left out, and nothing is reached through it.
pub fn closure(deps: &[Vec<u32>], roots: &[u32], stop: &[bool]) -> Vec<u32> {
    let mut seen = vec![false; deps.len()];
    let mut order = Vec::new();
    let mut queue = VecDeque::new();
    for &root in roots {
        let root_at = root as usize;
        if root_at < deps.len() && !stop[root_at] && !std::mem::replace(&mut seen[root_at], true) {
            order.push(root);
            queue.push_back(root);
        }
    }
    while let Some(term) = queue.pop_front() {
        for &next in &deps[term as usize] {
            let next_at = next as usize;
            if next_at < deps.len()
                && !stop[next_at]
                && !std::mem::replace(&mut seen[next_at], true)
            {
                order.push(next);
                queue.push_back(next);
            }
        }
    }
    order
}

/// For each term, whether it is built, directly or not, from a term in `hidden`.
pub fn built_from(deps: &[Vec<u32>], hidden: &[u32]) -> Vec<bool> {
    // The reverse of `deps`: what each term is a part of.
    let mut parts: Vec<Vec<u32>> = vec![Vec::new(); deps.len()];
    for (term, built) in deps.iter().enumerate() {
        for &part in built {
            if let Some(list) = parts.get_mut(part as usize) {
                list.push(crate::graph::ordinal(term));
            }
        }
    }
    let mut reached = vec![false; deps.len()];
    let mut queue: VecDeque<u32> = hidden
        .iter()
        .copied()
        .filter(|&h| (h as usize) < deps.len())
        .collect();
    while let Some(term) = queue.pop_front() {
        for &whole in &parts[term as usize] {
            if !std::mem::replace(&mut reached[whole as usize], true) {
                queue.push_back(whole);
            }
        }
    }
    reached
}

/// The terms to show for `question` (in lower case): `names` as for [`mentioned`], `deps` as for
/// [`closure`], `found` the terms search found by meaning, best first, `hidden` the terms to hide,
/// and at most `asked` terms asked for and `shown` shown in all.
pub fn plan(
    question: &str,
    names: &[Vec<&str>],
    deps: &[Vec<u32>],
    found: &[u32],
    hidden: &[u32],
    asked: usize,
    shown: usize,
) -> Plan {
    let mut stop = vec![false; deps.len()];
    for &h in hidden {
        if let Some(slot) = stop.get_mut(h as usize) {
            *slot = true;
        }
    }
    let named = mentioned(question, names);
    let mut chosen: Vec<u32> = Vec::new();
    for term in named.iter().copied().chain(found.iter().copied()) {
        if !stop.get(term as usize).copied().unwrap_or(true) && !chosen.contains(&term) {
            chosen.push(term);
        }
    }
    chosen.truncate(asked);
    let named: Vec<u32> = chosen
        .iter()
        .copied()
        .filter(|t| named.contains(t))
        .collect();
    let mut everything = closure(deps, &chosen, &stop);
    everything.truncate(shown);
    Plan {
        asked: chosen,
        named,
        shown: everything,
        built_from_hidden: built_from(deps, hidden),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names<'a>(all: &[&'a [&'a str]]) -> Vec<Vec<&'a str>> {
        all.iter().map(|n| n.to_vec()).collect()
    }

    #[test]
    fn a_term_is_named_by_its_name_its_acronym_its_initials_or_a_synonym() {
        let terms = names(&[
            &["signal-to-noise quality indicator (snqi)"],
            &["return on investment"],
            &["revenue", "turnover"],
            &["net"],
        ]);
        assert_eq!(mentioned("what is the snqi of a channel", &terms), [0]);
        assert_eq!(
            mentioned("average return on investment by year", &terms),
            [1]
        );
        assert_eq!(mentioned("roi by year", &terms), [1]);
        assert_eq!(mentioned("total turnover and revenue", &terms), [2]);
        // Plurals, the order of the question, and a name too short to be one.
        assert_eq!(mentioned("revenues per snqi, then roi", &terms), [2, 0, 1]);
        assert_eq!(mentioned("how many are net", &terms), [3]);
        assert!(mentioned("signal quality", &terms).is_empty());
    }

    #[test]
    fn a_hidden_name_is_found_as_a_question_finds_a_term_and_as_short_as_it_likes() {
        let terms = names(&[
            &["signal-to-noise quality indicator (snqi)"],
            &["return on investment"],
            &["revenue", "turnover"],
            &["ai"],
        ]);
        assert_eq!(
            find("signal-to-noise quality indicator (snqi)", &terms),
            Some(0)
        );
        assert_eq!(find("snqi", &terms), Some(0));
        assert_eq!(find("signal to noise quality indicator", &terms), Some(0));
        assert_eq!(find("roi", &terms), Some(1));
        assert_eq!(find("Turnover".to_lowercase().as_str(), &terms), Some(2));
        assert_eq!(find("ai", &terms), Some(3));
        assert_eq!(find("signal", &terms), None);
        assert_eq!(find("", &terms), None);
        // A name beats initials: "roi" is a term's name, and another's initials.
        let both = names(&[&["return on investment"], &["roi"]]);
        assert_eq!(find("roi", &both), Some(1));
    }

    #[test]
    fn plurals_are_those_search_forms() {
        let terms = names(&[&["bus"], &["order item"], &["sales"]]);
        // "buses" has the forms "buse" and "bus"; a plural alias matches a singular question.
        assert_eq!(mentioned("buses", &terms), [0]);
        assert_eq!(mentioned("order items by day", &terms), [1]);
        assert_eq!(mentioned("one sale", &terms), [2]);
    }

    #[test]
    fn two_letter_initials_are_not_a_name() {
        let terms = names(&[&["item sales"]]);
        assert!(mentioned("what is the is", &terms).is_empty());
        assert_eq!(mentioned("item sales last year", &terms), [0]);
    }

    #[test]
    fn the_closure_lists_roots_first_then_each_layer_and_stops_at_hidden_terms() {
        // 0 is built from 1 and 2; 1 from 3; 2 from 3 and 4; 5 stands alone.
        let deps = vec![vec![1, 2], vec![3], vec![3, 4], vec![], vec![], vec![]];
        let none = vec![false; 6];
        assert_eq!(closure(&deps, &[0], &none), [0, 1, 2, 3, 4]);
        assert_eq!(closure(&deps, &[5, 2], &none), [5, 2, 3, 4]);
        let mut stop = none.clone();
        stop[1] = true;
        // 3 is still reached through 2; 1 is not shown.
        assert_eq!(closure(&deps, &[0], &stop), [0, 2, 3, 4]);
        stop[2] = true;
        assert_eq!(closure(&deps, &[0], &stop), [0]);
        // A cycle ends.
        assert_eq!(closure(&[vec![1], vec![0]], &[0], &[false, false]), [0, 1]);
    }

    #[test]
    fn a_term_built_from_a_hidden_one_has_its_formula_kept_back() {
        let deps = vec![vec![1, 2], vec![3], vec![], vec![], vec![0]];
        assert_eq!(built_from(&deps, &[3]), [true, true, false, false, true]);
        assert_eq!(built_from(&deps, &[]), [false; 5]);
        assert_eq!(built_from(&deps, &[9]), [false; 5]);
    }

    #[test]
    fn the_plan_names_then_finds_and_hides() {
        let terms = names(&[&["net revenue"], &["gross revenue"], &["tax"], &["margin"]]);
        // margin is built from net revenue, which is built from gross revenue and tax.
        let deps = vec![vec![1, 2], vec![], vec![], vec![0]];
        let plan = plan("margin and tax", &terms, &deps, &[1], &[], 8, 8);
        assert_eq!(plan.asked, [3, 2, 1]);
        assert_eq!(plan.named, [3, 2]);
        assert_eq!(plan.shown, [3, 2, 1, 0]);
        assert_eq!(plan.built_from_hidden, [false; 4]);
        // Hiding gross revenue removes it, and the formulas of what it is part of.
        let hidden = super::plan("margin and tax", &terms, &deps, &[1], &[1], 8, 8);
        assert_eq!(hidden.asked, [3, 2]);
        assert_eq!(hidden.shown, [3, 2, 0]);
        assert_eq!(hidden.built_from_hidden, [true, false, false, true]);
        // The limits.
        let small = super::plan("margin", &terms, &deps, &[2, 1], &[], 2, 3);
        assert_eq!(small.asked, [3, 2]);
        assert_eq!(small.shown, [3, 2, 0]);
    }
}

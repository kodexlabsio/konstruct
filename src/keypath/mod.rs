//! The shortest chain of joins between relations over declared foreign keys.
//!
//! A foreign key joins two relations whatever the ontology says about them, so a question about
//! two tables that no entity holds still has an answer: the fewest keys that lead from one to the
//! other. The search is breadth first from every start at once, and links are tried in the order
//! given, so equal chains are broken the same way on every run.

use std::collections::VecDeque;

#[cfg(feature = "python")]
pub(crate) mod python;

/// One step of a path: the link taken, and whether it is walked from its first relation to its
/// second.
pub type Step = (u32, bool);

/// The fewest links, as steps, from any of `starts` to any of `ends`. A link joins two relations
/// (`links[i]` is `(from, to)`, the referring side first) and may be walked either way. A
/// relation that is both a start and an end gives the empty path; `None` means no chain joins
/// them.
pub fn shortest(links: &[(u32, u32)], starts: &[u32], ends: &[u32]) -> Option<Vec<Step>> {
    let relations = links
        .iter()
        .flat_map(|&(a, b)| [a, b])
        .chain(starts.iter().copied())
        .chain(ends.iter().copied())
        .max()
        .map_or(0, |m| m as usize + 1);
    let mut is_end = vec![false; relations];
    for &end in ends {
        is_end[end as usize] = true;
    }
    // For each relation, the links that touch it, in link order.
    let mut touching: Vec<Vec<(u32, bool)>> = vec![Vec::new(); relations];
    for (index, &(from, to)) in links.iter().enumerate() {
        let index = u32::try_from(index).ok()?;
        touching[from as usize].push((index, true));
        if from != to {
            touching[to as usize].push((index, false));
        }
    }
    let mut back: Vec<Option<(u32, Step)>> = vec![None; relations];
    let mut seen = vec![false; relations];
    let mut queue = VecDeque::new();
    for &start in starts {
        if !std::mem::replace(&mut seen[start as usize], true) {
            queue.push_back(start);
        }
    }
    while let Some(here) = queue.pop_front() {
        if is_end[here as usize] {
            let mut path = Vec::new();
            let mut at = here;
            while let Some((before, step)) = back[at as usize] {
                path.push(step);
                at = before;
            }
            path.reverse();
            return Some(path);
        }
        for &(index, forward) in &touching[here as usize] {
            let (from, to) = links[index as usize];
            let there = if forward { to } else { from };
            if !std::mem::replace(&mut seen[there as usize], true) {
                back[there as usize] = Some((here, (index, forward)));
                queue.push_back(there);
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_chain_is_walked_in_either_direction() {
        // 0 -> 1, 2 -> 1, 2 -> 3
        let links = [(0, 1), (2, 1), (2, 3)];
        assert_eq!(
            shortest(&links, &[0], &[3]),
            Some(vec![(0, true), (1, false), (2, true)])
        );
        assert_eq!(
            shortest(&links, &[3], &[0]),
            Some(vec![(2, false), (1, true), (0, false)])
        );
    }

    #[test]
    fn the_fewest_links_win_and_ties_go_to_the_first_link() {
        // 0 - 1 - 2 - 3 and a shortcut 0 - 3, then a longer twin of it through 4.
        let links = [(0, 1), (1, 2), (2, 3), (0, 3), (0, 4), (4, 3)];
        assert_eq!(shortest(&links, &[0], &[3]), Some(vec![(3, true)]));
        let links = [(0, 4), (4, 3), (0, 5), (5, 3)];
        assert_eq!(
            shortest(&links, &[0], &[3]),
            Some(vec![(0, true), (1, true)])
        );
    }

    #[test]
    fn a_relation_that_starts_and_ends_needs_no_join() {
        assert_eq!(shortest(&[(0, 1)], &[1, 0], &[0]), Some(Vec::new()));
    }

    #[test]
    fn the_nearest_of_several_starts_and_ends_is_found() {
        let links = [(0, 1), (1, 2), (5, 6)];
        assert_eq!(shortest(&links, &[0, 2], &[1]), Some(vec![(0, true)]));
        assert_eq!(
            shortest(&links, &[0], &[2, 6]),
            Some(vec![(0, true), (1, true)])
        );
    }

    #[test]
    fn unconnected_relations_have_no_path() {
        assert_eq!(shortest(&[(0, 1), (2, 3)], &[0], &[3]), None);
        assert_eq!(shortest(&[], &[], &[1]), None);
    }

    #[test]
    fn a_self_reference_is_one_link_and_never_a_loop() {
        assert_eq!(
            shortest(&[(0, 0), (0, 1)], &[0], &[1]),
            Some(vec![(1, true)])
        );
    }
}

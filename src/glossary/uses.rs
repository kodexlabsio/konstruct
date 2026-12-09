//! The graph of `uses`: which terms a term is built from. Cycles are found with an iterative
//! Tarjan, so a long chain cannot overflow the stack, and what a term is built from, directly or
//! not, is worked out for one term at a time and bounded by a budget of steps, so a hostile glossary costs
//! bounded time and memory.

use std::collections::VecDeque;

/// The most edges one question may follow, and the most terms its answer may hold.
pub const MAX_STEPS: usize = 20_000_000;
pub const MAX_CLOSURE: usize = 10_000;

/// The strongly connected components of `edges` that hold more than one node, each as a cycle
/// through its smallest node, in order of that node: the nodes in the order the cycle visits
/// them, the first not repeated at the end.
pub fn cycles(edges: &[Vec<u32>]) -> Vec<Vec<u32>> {
    let mut found: Vec<Vec<u32>> = components(edges)
        .into_iter()
        .filter(|component| component.len() > 1)
        .map(|component| cycle_in(edges, &component))
        .collect();
    found.sort_by_key(|cycle| cycle[0]);
    found
}

const UNSEEN: u32 = u32::MAX;

fn components(edges: &[Vec<u32>]) -> Vec<Vec<u32>> {
    let n = edges.len();
    let mut index = vec![UNSEEN; n];
    let mut low = vec![0u32; n];
    let mut on_stack = vec![false; n];
    let mut stack: Vec<u32> = Vec::new();
    let mut calls: Vec<(u32, usize)> = Vec::new();
    let mut next = 0u32;
    let mut out = Vec::new();
    for root in 0..n as u32 {
        if index[root as usize] != UNSEEN {
            continue;
        }
        index[root as usize] = next;
        low[root as usize] = next;
        next += 1;
        stack.push(root);
        on_stack[root as usize] = true;
        calls.push((root, 0));
        while let Some(&(v, at)) = calls.last() {
            if let Some(&w) = edges[v as usize].get(at) {
                calls.last_mut().expect("a call is open").1 += 1;
                if index[w as usize] == UNSEEN {
                    index[w as usize] = next;
                    low[w as usize] = next;
                    next += 1;
                    stack.push(w);
                    on_stack[w as usize] = true;
                    calls.push((w, 0));
                } else if on_stack[w as usize] {
                    low[v as usize] = low[v as usize].min(index[w as usize]);
                }
            } else {
                calls.pop();
                if low[v as usize] == index[v as usize] {
                    let mut component = Vec::new();
                    while let Some(w) = stack.pop() {
                        on_stack[w as usize] = false;
                        component.push(w);
                        if w == v {
                            break;
                        }
                    }
                    out.push(component);
                }
                if let Some(&(parent, _)) = calls.last() {
                    low[parent as usize] = low[parent as usize].min(low[v as usize]);
                }
            }
        }
    }
    out
}

/// The shortest cycle that passes through the smallest node of `component`.
fn cycle_in(edges: &[Vec<u32>], component: &[u32]) -> Vec<u32> {
    let start = *component.iter().min().expect("a component has a node");
    let inside: std::collections::HashSet<u32> = component.iter().copied().collect();
    let mut parent: std::collections::HashMap<u32, u32> = std::collections::HashMap::new();
    let mut queue = VecDeque::from([start]);
    while let Some(v) = queue.pop_front() {
        for &w in &edges[v as usize] {
            if !inside.contains(&w) {
                continue;
            }
            if w == start {
                let mut path = vec![v];
                let mut at = v;
                while at != start {
                    at = parent[&at];
                    path.push(at);
                }
                path.reverse();
                return path;
            }
            if let std::collections::hash_map::Entry::Vacant(slot) = parent.entry(w) {
                slot.insert(v);
                queue.push_back(w);
            }
        }
    }
    vec![start]
}

/// Every node reachable from `start` by following the nodes `next` gives for each, not counting
/// `start`, in the order they are found: what a term is built from, directly or not. `None` when
/// it would be more than [`MAX_CLOSURE`] nodes or take more than [`MAX_STEPS`] edges to find, so
/// one question about a hostile glossary costs bounded time and memory.
///
/// # Errors
///
/// The first error `next` gives.
pub fn reach_by<K, E>(
    start: &K,
    mut next: impl FnMut(&K) -> Result<Vec<K>, E>,
) -> Result<Option<Vec<K>>, E>
where
    K: Clone + Eq + std::hash::Hash,
{
    let mut seen: std::collections::HashSet<K> = std::collections::HashSet::from([start.clone()]);
    let mut steps = 0usize;
    let mut reached: Vec<K> = Vec::new();
    let mut pending = vec![start.clone()];
    while let Some(v) = pending.pop() {
        for w in next(&v)? {
            steps += 1;
            if steps > MAX_STEPS {
                return Ok(None);
            }
            if seen.insert(w.clone()) {
                reached.push(w.clone());
                if reached.len() > MAX_CLOSURE {
                    return Ok(None);
                }
                pending.push(w);
            }
        }
    }
    Ok(Some(reached))
}

/// [`reach_by`] over the nodes of `edges` (lists of successors by position), sorted.
pub fn reach(edges: &[Vec<u32>], start: u32) -> Option<Vec<u32>> {
    let found: Result<_, std::convert::Infallible> =
        reach_by(&start, |&v| Ok(edges[v as usize].clone()));
    found.ok()?.map(|mut reached| {
        reached.sort_unstable();
        reached
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_chain_has_no_cycle_and_its_closure_is_what_follows() {
        let edges = vec![vec![1], vec![2], vec![]];
        assert!(cycles(&edges).is_empty());
        assert_eq!(reach(&edges, 0), Some(vec![1, 2]));
        assert_eq!(reach(&edges, 2), Some(vec![]));
    }

    #[test]
    fn a_cycle_is_found_once_from_its_smallest_node() {
        let edges = vec![vec![1], vec![2], vec![0, 3], vec![]];
        assert_eq!(cycles(&edges), vec![vec![0, 1, 2]]);
        // Inside a cycle every member reaches the others, never itself.
        assert_eq!(reach(&edges, 0), Some(vec![1, 2, 3]));
    }

    #[test]
    fn two_cycles_are_two_reports() {
        let edges = vec![vec![1], vec![0], vec![3], vec![2]];
        assert_eq!(cycles(&edges), vec![vec![0, 1], vec![2, 3]]);
    }

    #[test]
    fn a_very_long_chain_does_not_overflow_the_stack() {
        let n = 300_000u32;
        let mut edges: Vec<Vec<u32>> = (1..n).map(|i| vec![i]).collect();
        edges.push(vec![0]);
        assert_eq!(cycles(&edges).len(), 1);
    }

    #[test]
    fn a_closure_that_is_too_large_is_left_out() {
        let n = MAX_CLOSURE as u32 + 5;
        let mut edges: Vec<Vec<u32>> = vec![(1..n).collect()];
        edges.extend((1..n).map(|_| Vec::new()));
        assert_eq!(reach(&edges, 0), None);
        assert_eq!(reach(&edges, 1), Some(vec![]));
    }

    #[test]
    fn nodes_named_by_far_apart_keys_cost_only_what_is_reached() {
        let found: Result<_, std::convert::Infallible> = reach_by(&0u32, |&v| {
            Ok(match v {
                0 => vec![u32::MAX],
                u32::MAX => vec![7, 0],
                _ => vec![],
            })
        });
        assert_eq!(found.unwrap(), Some(vec![u32::MAX, 7]));
    }
}

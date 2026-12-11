//! The ledger's Merkle sum tree: a Merkle tree over the runs whose every node also carries the
//! totals of the runs beneath it (numbers stated, traced and refused, claims passed and struck) and
//! their money at stake, its mass. A sampled run's path to the root therefore shows both that it is
//! one of the runs signed and that its measures are in the totals signed, and the masses give the
//! walk by which monetary unit sampling picks the run that covers a point of the total.
//!
//! A parent's hash covers both children's totals, masses and hashes, never its own; a verifier
//! climbing from a leaf computes each node on the way. The shape is RFC 6962's, as the proofs'
//! tree (`crate::proof::tree`), with the same BLAKE2b and the same leaf, node and seal prefixes.

use super::Error;
use crate::proof::tree::{Hash, digest};

/// The domain of a leaf: one run's canonical line in the ledger.
pub const LEAF_DOMAIN: &[u8] = b"konstruct-attest-run-v1\0";
/// How many totals a node carries.
pub const MEASURES: usize = 5;
pub type Totals = [u64; MEASURES];

/// A node: its hash, the totals of the runs beneath it and their money at stake.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Node {
    pub hash: Hash,
    pub totals: Totals,
    pub mass: u128,
}

impl Node {
    /// The leaf of a run, from its canonical line and the measures that line states.
    pub fn leaf(line: &str, totals: Totals, mass: u128) -> Node {
        Node {
            hash: digest(&[&[0x00], LEAF_DOMAIN, line.as_bytes()]),
            totals,
            mass,
        }
    }

    fn bytes(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(MEASURES * 8 + 16 + 32);
        for total in self.totals {
            out.extend_from_slice(&total.to_be_bytes());
        }
        out.extend_from_slice(&self.mass.to_be_bytes());
        out.extend_from_slice(&self.hash);
        out
    }

    /// The node over two children, its totals and mass the sums of theirs.
    ///
    /// # Errors
    ///
    /// [`Error::Malformed`] when a sum overflows.
    pub fn join(left: &Node, right: &Node) -> Result<Node, Error> {
        let overflow = || Error::Malformed("the totals are too large to add".into());
        let mut totals = [0u64; MEASURES];
        for (i, total) in totals.iter_mut().enumerate() {
            *total = left.totals[i]
                .checked_add(right.totals[i])
                .ok_or_else(overflow)?;
        }
        Ok(Node {
            hash: digest(&[&[0x01], &left.bytes(), &right.bytes()]),
            totals,
            mass: left.mass.checked_add(right.mass).ok_or_else(overflow)?,
        })
    }
}

/// The hash a ledger states: the top node sealed with the number of leaves, or, for a period with
/// no run, the seal of nothing.
pub fn seal(top: Option<&Node>, leaves: u64) -> Hash {
    match top {
        Some(top) => digest(&[&[0x02], &leaves.to_be_bytes(), &top.bytes()]),
        None => digest(&[&[0x02], &0u64.to_be_bytes()]),
    }
}

/// A sibling on the way from a leaf to the root.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Sibling {
    pub hash: Hash,
    pub totals: Totals,
    pub mass: u128,
}

/// A tree over the leaves in their order.
pub struct Tree {
    levels: Vec<Vec<Node>>,
}

impl Tree {
    /// # Errors
    ///
    /// [`Error::Malformed`] when a total overflows.
    pub fn new(leaves: Vec<Node>) -> Result<Tree, Error> {
        let mut levels = vec![leaves];
        while levels.last().is_some_and(|level| level.len() > 1) {
            let below = levels.last().expect("a level");
            let mut level = Vec::with_capacity(below.len().div_ceil(2));
            for pair in below.chunks(2) {
                level.push(match pair {
                    [left, right] => Node::join(left, right)?,
                    [only] => only.clone(),
                    _ => unreachable!("chunks of two"),
                });
            }
            levels.push(level);
        }
        Ok(Tree { levels })
    }

    pub fn leaves(&self) -> usize {
        self.levels[0].len()
    }

    pub fn root(&self) -> Option<&Node> {
        self.levels.last().and_then(|level| level.first())
    }

    pub fn sealed(&self) -> Hash {
        seal(self.root(), self.leaves() as u64)
    }

    pub fn path(&self, index: usize) -> Vec<Sibling> {
        let mut at = index;
        let mut path = Vec::new();
        for level in &self.levels[..self.levels.len() - 1] {
            if let Some(sibling) = level.get(at ^ 1) {
                path.push(Sibling {
                    hash: sibling.hash,
                    totals: sibling.totals,
                    mass: sibling.mass,
                });
            }
            at /= 2;
        }
        path
    }

    /// The leaf that covers `point` of the total money at stake: at each node, the left child
    /// covers the first of its mass and the right the rest.
    pub fn find(&self, point: u128) -> Option<usize> {
        let root = self.root()?;
        if point >= root.mass {
            return None;
        }
        let (mut left_over, mut at) = (point, 0usize);
        for level in self.levels[..self.levels.len() - 1].iter().rev() {
            let left = 2 * at;
            at = match level.get(left + 1) {
                Some(_) if left_over >= level[left].mass => {
                    left_over -= level[left].mass;
                    left + 1
                }
                _ => left,
            };
        }
        Some(at)
    }
}

#[derive(Clone, Copy, Debug)]
struct Step {
    on_right: bool,
    sibling_mass: u128,
    child_mass: u128,
}

/// What climbing from a leaf leads to: the sealed hash, the root as computed on the way, and the
/// masses seen, which say which points of the total the leaf covers.
#[derive(Debug)]
pub struct Climb {
    pub sealed: Hash,
    pub root: Node,
    steps: Vec<Step>,
}

impl Climb {
    /// Whether the climbed leaf is the one that covers `point`: the walk of [`Tree::find`] over
    /// the masses the climb saw.
    pub fn covers(&self, point: u128) -> bool {
        let mut left_over = point;
        if left_over >= self.root.mass {
            return false;
        }
        for step in self.steps.iter().rev() {
            if step.on_right {
                if left_over < step.sibling_mass {
                    return false;
                }
                left_over -= step.sibling_mass;
            }
            if left_over >= step.child_mass {
                return false;
            }
        }
        true
    }
}

/// Climbs from `node`, a leaf the verifier computed, at `index` of `leaves`, through `path`.
///
/// # Errors
///
/// [`Error::Malformed`] for an index outside the tree, a path of the wrong length or totals that
/// overflow.
pub fn climb(node: Node, index: u64, leaves: u64, path: &[Sibling]) -> Result<Climb, Error> {
    if index >= leaves {
        return Err(Error::Malformed(format!(
            "run {index} is not among the {leaves} runs of the ledger"
        )));
    }
    let expected = crate::proof::tree::path_length(index, leaves);
    if path.len() != expected {
        return Err(Error::Malformed(format!(
            "the path of run {index} has {} steps where a ledger of {leaves} runs has {expected}",
            path.len()
        )));
    }
    let (mut at, mut len) = (index, leaves);
    let mut siblings = path.iter();
    let mut node = node;
    let mut steps = Vec::with_capacity(path.len());
    while len > 1 {
        if (at ^ 1) < len {
            let sibling = siblings.next().expect("counted");
            let other = Node {
                hash: sibling.hash,
                totals: sibling.totals,
                mass: sibling.mass,
            };
            let on_right = !at.is_multiple_of(2);
            steps.push(Step {
                on_right,
                sibling_mass: sibling.mass,
                child_mass: node.mass,
            });
            node = if on_right {
                Node::join(&other, &node)?
            } else {
                Node::join(&node, &other)?
            };
        }
        at /= 2;
        len = len.div_ceil(2);
    }
    Ok(Climb {
        sealed: seal(Some(&node), leaves),
        root: node,
        steps,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn leaves(masses: &[u128]) -> Vec<Node> {
        masses
            .iter()
            .enumerate()
            .map(|(i, &m)| Node::leaf(&format!("run {i}"), [i as u64, 1, 0, 0, 0], m))
            .collect()
    }

    #[test]
    fn every_leaf_climbs_to_the_root_with_the_totals() {
        for n in 1..=9usize {
            let masses: Vec<u128> = (0..n as u128).map(|i| i * 7 + 1).collect();
            let nodes = leaves(&masses);
            let tree = Tree::new(nodes.clone()).unwrap();
            let root = tree.root().unwrap().clone();
            assert_eq!(root.totals[1], n as u64);
            assert_eq!(root.mass, masses.iter().sum::<u128>());
            for (i, leaf) in nodes.into_iter().enumerate() {
                let climbed = climb(leaf, i as u64, n as u64, &tree.path(i)).unwrap();
                assert_eq!(climbed.sealed, tree.sealed());
                assert_eq!(climbed.root, root);
            }
        }
    }

    #[test]
    fn a_point_is_covered_by_the_leaf_find_gives_and_no_other() {
        let nodes = leaves(&[5, 0, 10, 1, 4]);
        let tree = Tree::new(nodes.clone()).unwrap();
        for point in 0..20u128 {
            let at = tree.find(point).unwrap();
            for (i, leaf) in nodes.iter().enumerate() {
                let climbed = climb(leaf.clone(), i as u64, 5, &tree.path(i)).unwrap();
                assert_eq!(climbed.covers(point), i == at, "point {point} leaf {i}");
            }
        }
        assert_eq!(tree.find(20), None);
    }

    #[test]
    fn a_changed_leaf_or_sibling_leads_to_another_root() {
        let nodes = leaves(&[1, 2, 3]);
        let tree = Tree::new(nodes.clone()).unwrap();
        let mut bent = nodes[0].clone();
        bent.totals[0] += 1;
        assert_ne!(
            climb(bent, 0, 3, &tree.path(0)).unwrap().sealed,
            tree.sealed()
        );
        let mut path = tree.path(0);
        path[0].totals[2] += 1;
        assert_ne!(
            climb(nodes[0].clone(), 0, 3, &path).unwrap().sealed,
            tree.sealed()
        );
        assert!(climb(nodes[0].clone(), 0, 3, &path[..1]).is_err());
        assert!(climb(nodes[0].clone(), 3, 3, &tree.path(0)).is_err());
        assert_eq!(Tree::new(Vec::new()).unwrap().sealed(), seal(None, 0));
    }
}

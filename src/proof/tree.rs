//! The Merkle sum tree: a Merkle tree whose every node also carries the partial aggregates of
//! the leaves under it, and their mass (the amount an auditor draws from), so that the root
//! commits to the rows and to what they add up to.
//!
//! A parent's hash covers both children's partials, masses and hashes, never its own: a verifier
//! that climbs from an opened leaf computes each node on the way from its children itself, and the
//! parent's hash binds what the sibling states. A node that states more than its children give is
//! therefore found by any opening beneath it (its stated value is not the one the climb computes),
//! though not by an opening elsewhere: what a sample can say about such a node is what the
//! sampling in `sample.rs` says. A node's stated sums must also fit in the mass beneath it, so a
//! node cannot state a large sum without stating a large mass, which the draws by amount reach.
//!
//! The tree has the shape of RFC 6962's: leaves in order, paired from the left, an odd node at
//! the end of a level carried up unchanged.

use super::Error;
use super::value::{Acc, Dec, Leaf, Value, varint};
use crate::identity::blake2b::Blake2b;

pub type Hash = [u8; 32];

/// The BLAKE2b digest, 32 bytes, of the concatenation of `parts`.
pub fn digest(parts: &[&[u8]]) -> Hash {
    let mut state = Blake2b::new(&[], 32);
    for part in parts {
        state.update(part);
    }
    let mut out = [0u8; 32];
    state.finish_into(&mut out);
    out
}

pub fn hex(bytes: &[u8]) -> String {
    use std::fmt::Write;
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        let _ = write!(out, "{byte:02x}");
    }
    out
}

pub fn unhex(text: &str) -> Option<Vec<u8>> {
    if !text.len().is_multiple_of(2) || !text.is_ascii() {
        return None;
    }
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).ok())
        .collect()
}

pub fn unhex_hash(text: &str) -> Option<Hash> {
    unhex(text)?.try_into().ok()
}

/// The aggregate functions a proof decomposes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Sum,
    Count,
    Avg,
    Min,
    Max,
}

impl Kind {
    pub fn parse(name: &str) -> Option<Kind> {
        Some(match name {
            "SUM" => Kind::Sum,
            "COUNT" => Kind::Count,
            "AVG" => Kind::Avg,
            "MIN" => Kind::Min,
            "MAX" => Kind::Max,
            _ => return None,
        })
    }

    pub fn name(self) -> &'static str {
        match self {
            Kind::Sum => "SUM",
            Kind::Count => "COUNT",
            Kind::Avg => "AVG",
            Kind::Min => "MIN",
            Kind::Max => "MAX",
        }
    }
}

/// What the leaves under a node add up to, for one aggregate.
#[derive(Clone, Debug, PartialEq)]
pub enum Partial {
    /// A sum; None while no leaf has a value.
    Sum(Option<Acc>),
    Count(u64),
    /// The sum and the number of values.
    Avg(Option<Acc>, u64),
    Min(Option<Value>),
    Max(Option<Value>),
}

fn add(a: Option<Acc>, b: Option<Acc>) -> Result<Option<Acc>, Error> {
    Ok(match (a, b) {
        (None, other) | (other, None) => other,
        (Some(a), Some(b)) => Some(Acc {
            value: a.value.plus(b.value)?,
            inexact: a.inexact || b.inexact,
        }),
    })
}

fn extreme(a: &Option<Value>, b: &Option<Value>, largest: bool) -> Result<Option<Value>, Error> {
    Ok(match (a, b) {
        (None, other) | (other, None) => other.clone(),
        (Some(a), Some(b)) => {
            let order = a.order(b).ok_or_else(|| {
                Error::new(format!("{} and {} cannot be ordered", a.show(), b.show()))
            })?;
            let keep_a = if largest {
                order.is_ge()
            } else {
                order.is_le()
            };
            Some(if keep_a { a.clone() } else { b.clone() })
        }
    })
}

impl Partial {
    /// The partial of one leaf's share.
    pub fn of(kind: Kind, share: &Value) -> Result<Partial, Error> {
        let number = || -> Result<Option<Acc>, Error> {
            match share {
                Value::Null => Ok(None),
                other => other
                    .number()
                    .map(|(value, inexact)| Some(Acc { value, inexact }))
                    .ok_or_else(|| {
                        Error::new(format!("the share {} is not a number", other.show()))
                    }),
            }
        };
        Ok(match kind {
            Kind::Sum => Partial::Sum(number()?),
            Kind::Count => Partial::Count(match number()? {
                Some(acc) if !acc.value.is_zero() => 1,
                _ => 0,
            }),
            Kind::Avg => {
                let acc = number()?;
                Partial::Avg(acc, u64::from(acc.is_some()))
            }
            Kind::Min => Partial::Min(non_null(share)),
            Kind::Max => Partial::Max(non_null(share)),
        })
    }

    pub fn combine(&self, other: &Partial) -> Result<Partial, Error> {
        Ok(match (self, other) {
            (Partial::Sum(a), Partial::Sum(b)) => Partial::Sum(add(*a, *b)?),
            (Partial::Count(a), Partial::Count(b)) => Partial::Count(
                a.checked_add(*b)
                    .ok_or_else(|| Error::new("a count overflows"))?,
            ),
            (Partial::Avg(a, m), Partial::Avg(b, n)) => Partial::Avg(
                add(*a, *b)?,
                m.checked_add(*n)
                    .ok_or_else(|| Error::new("a count overflows"))?,
            ),
            (Partial::Min(a), Partial::Min(b)) => Partial::Min(extreme(a, b, false)?),
            (Partial::Max(a), Partial::Max(b)) => Partial::Max(extreme(a, b, true)?),
            _ => return Err(Error::new("partial aggregates of different kinds")),
        })
    }

    pub fn encode(&self, out: &mut Vec<u8>) {
        let optional = |acc: &Option<Acc>, out: &mut Vec<u8>| match acc {
            Some(acc) => {
                out.push(1);
                acc.encode(out);
            }
            None => out.push(0),
        };
        match self {
            Partial::Sum(acc) => {
                out.push(b'S');
                optional(acc, out);
            }
            Partial::Count(n) => {
                out.push(b'C');
                varint(*n, out);
            }
            Partial::Avg(acc, n) => {
                out.push(b'A');
                optional(acc, out);
                varint(*n, out);
            }
            Partial::Min(value) | Partial::Max(value) => {
                out.push(if matches!(self, Partial::Min(_)) {
                    b'm'
                } else {
                    b'M'
                });
                match value {
                    Some(value) => {
                        out.push(1);
                        value.encode(out);
                    }
                    None => out.push(0),
                }
            }
        }
    }

    /// The value the aggregate has: a SUM of nothing is NULL, a COUNT of nothing is 0.
    pub fn result(&self) -> Result<(Value, bool), Error> {
        Ok(match self {
            Partial::Sum(None) | Partial::Avg(None, _) => (Value::Null, false),
            Partial::Sum(Some(acc)) => (Value::Num(acc.value), acc.inexact),
            Partial::Count(n) => (Value::int(i128::from(*n)), false),
            Partial::Avg(Some(acc), n) => {
                let count = Dec::int(i128::from(*n));
                let text = divide(acc.value, count)?;
                (Value::Num(text), true)
            }
            Partial::Min(value) | Partial::Max(value) => {
                (value.clone().unwrap_or(Value::Null), false)
            }
        })
    }

    /// The partial as JSON, for the proof's root aggregate and the paths.
    pub fn to_json(&self) -> serde_json::Value {
        use serde_json::{Map, Value as Json};
        let acc = |acc: &Option<Acc>| match acc {
            Some(acc) => Json::String(acc.value.text()),
            None => Json::Null,
        };
        let mut map = Map::new();
        match self {
            Partial::Sum(a) => {
                map.insert("sum".into(), acc(a));
                map.insert("inexact".into(), Json::Bool(a.is_some_and(|a| a.inexact)));
            }
            Partial::Count(n) => {
                map.insert("count".into(), Json::from(*n));
            }
            Partial::Avg(a, n) => {
                map.insert("sum".into(), acc(a));
                map.insert("inexact".into(), Json::Bool(a.is_some_and(|a| a.inexact)));
                map.insert("count".into(), Json::from(*n));
            }
            Partial::Min(v) => {
                map.insert("min".into(), v.as_ref().map_or(Json::Null, Value::to_json));
            }
            Partial::Max(v) => {
                map.insert("max".into(), v.as_ref().map_or(Json::Null, Value::to_json));
            }
        }
        Json::Object(map)
    }

    pub fn from_json(kind: Kind, json: &serde_json::Value) -> Result<Partial, Error> {
        let bad = || Error::new(format!("a {} partial aggregate is malformed", kind.name()));
        let map = json.as_object().ok_or_else(bad)?;
        let acc = || -> Result<Option<Acc>, Error> {
            match map.get("sum") {
                Some(serde_json::Value::Null) => Ok(None),
                Some(serde_json::Value::String(text)) => Ok(Some(Acc {
                    value: Dec::parse(text)?,
                    inexact: map
                        .get("inexact")
                        .and_then(serde_json::Value::as_bool)
                        .ok_or_else(bad)?,
                })),
                _ => Err(bad()),
            }
        };
        let count = || {
            map.get("count")
                .and_then(serde_json::Value::as_u64)
                .ok_or_else(bad)
        };
        let extreme = |key: &str| -> Result<Option<Value>, Error> {
            match map.get(key).ok_or_else(bad)? {
                serde_json::Value::Null => Ok(None),
                other => Value::from_json(other).map(Some),
            }
        };
        Ok(match kind {
            Kind::Sum => Partial::Sum(acc()?),
            Kind::Count => Partial::Count(count()?),
            Kind::Avg => Partial::Avg(acc()?, count()?),
            Kind::Min => Partial::Min(extreme("min")?),
            Kind::Max => Partial::Max(extreme("max")?),
        })
    }
}

fn non_null(value: &Value) -> Option<Value> {
    match value {
        Value::Null => None,
        other => Some(other.clone()),
    }
}

/// `a / b` for a count `b`, truncated at the decimals 128 bits hold: an average is stated to
/// that precision and compared with the result within a tolerance, never exactly.
fn divide(a: Dec, b: Dec) -> Result<Dec, Error> {
    if b.is_zero() || b.scale != 0 {
        return Err(Error::new("an average divides by a positive count"));
    }
    let (mut numerator, mut scale) = (a.mantissa, a.scale);
    while scale < 24 {
        match numerator.checked_mul(10) {
            Some(next) => numerator = next,
            None => break,
        }
        scale += 1;
    }
    Ok(Dec::normalised(numerator / b.mantissa, scale))
}

/// The partials of a node: one per aggregate.
pub type Partials = Vec<Partial>;

pub fn combine_all(a: &Partials, b: &Partials) -> Result<Partials, Error> {
    if a.len() != b.len() {
        return Err(Error::new("partial aggregates of different counts"));
    }
    a.iter().zip(b).map(|(a, b)| a.combine(b)).collect()
}

pub fn encode_partials(partials: &Partials) -> Vec<u8> {
    let mut out = Vec::new();
    varint(partials.len() as u64, &mut out);
    for partial in partials {
        partial.encode(&mut out);
    }
    out
}

pub fn leaf_partials(kinds: &[Kind], leaf: &Leaf) -> Result<Partials, Error> {
    if leaf.shares.len() != kinds.len() {
        return Err(Error::new(format!(
            "a leaf has {} shares for {} aggregates",
            leaf.shares.len(),
            kinds.len()
        )));
    }
    kinds
        .iter()
        .zip(&leaf.shares)
        .map(|(kind, share)| Partial::of(*kind, share))
        .collect()
}

/// What a leaf is worth when an auditor draws from the total by amount: its shares of the sums
/// and averages, in absolute value and in millionths, or one where the metric has none (a count,
/// a minimum or a maximum), which makes the draw by amount a draw by leaf.
pub fn leaf_mass(kinds: &[Kind], shares: &[Value]) -> Result<u128, Error> {
    let mut mass = 0u128;
    let mut weighed = false;
    for (kind, share) in kinds.iter().zip(shares) {
        if !matches!(kind, Kind::Sum | Kind::Avg) {
            continue;
        }
        weighed = true;
        if let Some((value, _)) = share.number() {
            mass = mass
                .checked_add(value.mills()?)
                .ok_or_else(|| Error::new("the amounts are too large to weigh"))?;
        }
    }
    Ok(if weighed { mass } else { 1 })
}

/// The hash of a leaf node: its salt, rows and shares, in their canonical bytes.
pub fn leaf_hash(leaf: &Leaf) -> Hash {
    digest(&[&[0x00], &leaf.encode()])
}

/// A node of the tree: its hash, what the leaves under it add up to, their mass, and how many
/// leaves are beneath it. The number of leaves is not in any hash: the verifier knows it from the
/// shape of the tree, which the number of leaves and the index decide.
#[derive(Clone, Debug)]
pub struct Node {
    pub hash: Hash,
    pub partials: Partials,
    pub mass: u128,
    pub leaves: u64,
}

impl Node {
    /// The node of one leaf. Its partials and mass are computed from the leaf, never stated.
    pub fn of_leaf(kinds: &[Kind], leaf: &Leaf) -> Result<Node, Error> {
        Ok(Node {
            hash: leaf_hash(leaf),
            partials: leaf_partials(kinds, leaf)?,
            mass: leaf_mass(kinds, &leaf.shares)?,
            leaves: 1,
        })
    }

    /// What a parent's hash covers of this child: its partials, its mass and its hash.
    fn bytes(&self) -> Vec<u8> {
        let mut out = encode_partials(&self.partials);
        out.extend_from_slice(&self.mass.to_be_bytes());
        out.extend_from_slice(&self.hash);
        out
    }

    /// The node over two children, from their partials and masses. It states no more than the
    /// leaves beneath it can give (see `check_claim`).
    pub fn join(left: &Node, right: &Node) -> Result<Node, Error> {
        let node = Node::join_unchecked(left, right)?;
        check_claim(&node.partials, node.mass, node.leaves)?;
        Ok(node)
    }

    /// The node over two children without the check of what it states: the attacks' tests build
    /// the lying parents that `join` refuses.
    pub(crate) fn join_unchecked(left: &Node, right: &Node) -> Result<Node, Error> {
        let partials = combine_all(&left.partials, &right.partials)?;
        let mass = left
            .mass
            .checked_add(right.mass)
            .ok_or_else(|| Error::new("the amounts are too large to weigh"))?;
        let leaves = left
            .leaves
            .checked_add(right.leaves)
            .ok_or_else(|| Error::new("the leaves overflow"))?;
        Ok(Node {
            hash: digest(&[&[0x01], &left.bytes(), &right.bytes()]),
            partials,
            mass,
            leaves,
        })
    }
}

/// What a node can state of the leaves beneath it. A sum is at most the mass beneath it, which is
/// the sum of the leaves' absolute shares and which no signed sum of them exceeds; a count, or
/// the count of an average, is at most the number of leaves beneath it, which the verifier knows.
/// A minimum or a maximum has no bound: a node can state any value, and only a draw of a leaf
/// beneath it shows that it is not theirs.
pub fn check_claim(partials: &Partials, mass: u128, leaves: u64) -> Result<(), Error> {
    for partial in partials {
        if let Partial::Sum(Some(acc)) | Partial::Avg(Some(acc), _) = partial {
            let size = acc.value.mills()?;
            if size > mass {
                return Err(Error::new(format!(
                    "a node states a sum of {} where the amounts beneath it weigh at most {} millionths",
                    acc.value.text(),
                    mass
                )));
            }
        }
        if let Partial::Count(n) | Partial::Avg(_, n) = partial
            && *n > leaves
        {
            return Err(Error::new(format!(
                "a node states a count of {n} where only {leaves} leaves are beneath it"
            )));
        }
    }
    Ok(())
}

/// The hash a commitment states: the top node, sealed with the number of leaves.
pub fn seal(top: &Node, leaves: u64) -> Hash {
    digest(&[&[0x02], &leaves.to_be_bytes(), &top.bytes()])
}

/// A tree over leaves in their order.
pub struct Tree {
    levels: Vec<Vec<Node>>,
}

/// A sibling on the way from a leaf to the root.
#[derive(Clone, Debug)]
pub struct Sibling {
    pub hash: Hash,
    pub partials: Partials,
    pub mass: u128,
}

impl Sibling {
    /// The sibling as a node, with the number of leaves its place in the tree gives it.
    fn node(&self, leaves: u64) -> Node {
        Node {
            hash: self.hash,
            partials: self.partials.clone(),
            mass: self.mass,
            leaves,
        }
    }
}

/// How many leaves are beneath node `at` of the level `level` above the leaves, in a tree of
/// `total` leaves: the leaves from `at * 2^level` up to `(at + 1) * 2^level`, or the last.
fn beneath(at: u64, level: u32, total: u64) -> u64 {
    let first = u128::from(at) << level;
    let end = (u128::from(at + 1) << level).min(u128::from(total));
    u64::try_from(end.saturating_sub(first)).unwrap_or(0)
}

impl Tree {
    /// Builds the tree over the leaves' nodes.
    pub fn new(leaves: Vec<Node>) -> Result<Tree, Error> {
        if leaves.is_empty() {
            return Err(Error::new("a commitment needs at least one leaf"));
        }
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

    pub fn root(&self) -> &Node {
        &self.levels.last().expect("a level")[0]
    }

    /// The commitment's hash: the root, sealed.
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
                    partials: sibling.partials.clone(),
                    mass: sibling.mass,
                });
            }
            at /= 2;
        }
        path
    }

    /// The leaf that covers `point` of the total mass, found by walking down from the root:
    /// at each node, the left child covers the first of its mass and the right the rest.
    pub fn find(&self, point: u128) -> Option<usize> {
        if point >= self.root().mass {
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

/// How many siblings the path of leaf `index` in a tree of `leaves` has.
pub fn path_length(index: u64, leaves: u64) -> usize {
    let (mut at, mut len, mut steps) = (index, leaves, 0);
    while len > 1 {
        if (at ^ 1) < len {
            steps += 1;
        }
        at /= 2;
        len = len.div_ceil(2);
    }
    steps
}

/// One level of a climb: which side the climbing node was on, and what each side weighs.
#[derive(Clone, Copy, Debug)]
struct Step {
    on_right: bool,
    sibling_mass: u128,
    child_mass: u128,
}

/// What climbing from a leaf to the root leads to.
#[derive(Debug)]
pub struct Climb {
    /// The sealed hash, which a commitment states.
    pub sealed: Hash,
    /// The root as the climb computed it: the partials and the mass it states.
    pub root: Node,
    steps: Vec<Step>,
}

impl Climb {
    /// Whether the climbed leaf is the one that covers `point` of the total mass: the same walk
    /// down from the root as `Tree::find`, over the masses the climb saw.
    pub fn covers(&self, point: u128) -> Result<(), Error> {
        let wrong = || {
            Error::new("the leaf opened is not the one that covers the point drawn from the total")
        };
        let mut left_over = point;
        if left_over >= self.root.mass {
            return Err(wrong());
        }
        for step in self.steps.iter().rev() {
            if step.on_right {
                if left_over < step.sibling_mass {
                    return Err(wrong());
                }
                left_over -= step.sibling_mass;
            }
            if left_over >= step.child_mass {
                return Err(wrong());
            }
        }
        Ok(())
    }
}

/// Climbs from `node` (a leaf's node, computed by the verifier) at `index` of `leaves`, through
/// the path's siblings, computing every node on the way from its children.
pub fn climb(node: Node, index: u64, leaves: u64, path: &[Sibling]) -> Result<Climb, Error> {
    if index >= leaves {
        return Err(Error::new(format!(
            "leaf {index} is not among the {leaves} leaves"
        )));
    }
    if path.len() != path_length(index, leaves) {
        return Err(Error::new(format!(
            "the path of leaf {index} has {} siblings where a tree of {leaves} leaves has {}",
            path.len(),
            path_length(index, leaves)
        )));
    }
    check_claim(&node.partials, node.mass, node.leaves)?;
    let (mut at, mut len, mut level) = (index, leaves, 0u32);
    let mut siblings = path.iter();
    let mut node = node;
    let mut steps = Vec::with_capacity(path.len());
    while len > 1 {
        if (at ^ 1) < len {
            let sibling = siblings.next().expect("counted");
            let beneath = beneath(at ^ 1, level, leaves);
            check_claim(&sibling.partials, sibling.mass, beneath)?;
            let on_right = !at.is_multiple_of(2);
            steps.push(Step {
                on_right,
                sibling_mass: sibling.mass,
                child_mass: node.mass,
            });
            node = if on_right {
                Node::join(&sibling.node(beneath), &node)?
            } else {
                Node::join(&node, &sibling.node(beneath))?
            };
        }
        at /= 2;
        len = len.div_ceil(2);
        level += 1;
    }
    Ok(Climb {
        sealed: seal(&node, leaves),
        root: node,
        steps,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proof::value::SourceRow;
    use std::collections::BTreeMap;

    fn leaf(n: i128) -> Leaf {
        Leaf {
            rows: vec![SourceRow {
                relation: "t".into(),
                values: BTreeMap::from([("x".to_string(), Value::int(n))]),
            }],
            shares: vec![Value::int(n), Value::int(1)],
            salt: vec![n as u8; 32],
        }
    }

    pub(crate) const KINDS: [Kind; 2] = [Kind::Sum, Kind::Count];

    fn tree(count: i128) -> (Tree, Vec<Leaf>) {
        let leaves: Vec<Leaf> = (1..=count).map(leaf).collect();
        let nodes = leaves
            .iter()
            .map(|leaf| Node::of_leaf(&KINDS, leaf).unwrap())
            .collect();
        (Tree::new(nodes).unwrap(), leaves)
    }

    #[test]
    fn the_root_adds_up_the_leaves_and_their_mass() {
        let (tree, _) = tree(10);
        assert_eq!(
            tree.root().partials,
            vec![
                Partial::Sum(Some(Acc {
                    value: Dec::int(55),
                    inexact: false
                })),
                Partial::Count(10)
            ]
        );
        assert_eq!(tree.root().mass, 55_000_000);
    }

    #[test]
    fn every_leaf_of_every_size_climbs_to_the_root() {
        for count in 1..=33 {
            let (tree, leaves) = tree(count);
            for (i, leaf) in leaves.iter().enumerate() {
                let node = Node::of_leaf(&KINDS, leaf).unwrap();
                let path = tree.path(i);
                assert_eq!(path.len(), path_length(i as u64, count as u64));
                let climbed = climb(node, i as u64, count as u64, &path).unwrap();
                assert_eq!(climbed.sealed, tree.sealed(), "{i} of {count}");
                assert_eq!(climbed.root.partials, tree.root().partials);
                assert_eq!(climbed.root.mass, tree.root().mass);
            }
        }
    }

    #[test]
    fn a_changed_leaf_a_changed_share_or_a_wrong_index_breaks_the_climb() {
        let (tree, leaves) = tree(9);
        let node = |leaf: &Leaf| Node::of_leaf(&KINDS, leaf).unwrap();
        let path = tree.path(4);
        let mut changed = leaves[4].clone();
        changed.rows[0].values.insert("x".into(), Value::int(99));
        assert_ne!(
            climb(node(&changed), 4, 9, &path).unwrap().sealed,
            tree.sealed()
        );
        let mut cheaper = leaves[4].clone();
        cheaper.shares[0] = Value::int(1);
        assert_ne!(
            climb(node(&cheaper), 4, 9, &path).unwrap().sealed,
            tree.sealed()
        );
        let mut resalted = leaves[4].clone();
        resalted.salt = vec![0; 32];
        assert_ne!(
            climb(node(&resalted), 4, 9, &path).unwrap().sealed,
            tree.sealed()
        );
        assert_ne!(
            climb(node(&leaves[4]), 5, 9, &tree.path(5)).unwrap().sealed,
            tree.sealed()
        );
        assert!(climb(node(&leaves[4]), 4, 9, &path[1..]).is_err());
        assert!(climb(node(&leaves[4]), 9, 9, &path).is_err());
        if let Ok(climbed) = climb(node(&leaves[4]), 4, 10, &path) {
            assert_ne!(climbed.sealed, tree.sealed());
        }
    }

    #[test]
    fn a_sibling_that_states_other_partials_than_the_tree_does_not_climb_to_the_root() {
        // The flaw of a sum tree whose hash does not cover what a sibling states: with the
        // sibling's partials free, a path can be made to add up to anything.
        let (tree, leaves) = tree(8);
        let node = Node::of_leaf(&KINDS, &leaves[0]).unwrap();
        let mut path = tree.path(0);
        path[0].partials[0] = Partial::Sum(Some(Acc {
            value: Dec::int(2),
            inexact: false,
        }));
        path[0].mass = 9_000_000;
        let climbed = climb(node, 0, 8, &path).unwrap();
        assert_ne!(climbed.sealed, tree.sealed());
    }

    #[test]
    fn a_node_that_states_more_than_its_children_is_found_beneath_it_and_only_there() {
        // Build the tree by hand with the parent of leaves 0 and 1 stating 1000 more.
        let leaves: Vec<Leaf> = (1..=4).map(leaf).collect();
        let nodes: Vec<Node> = leaves
            .iter()
            .map(|leaf| Node::of_leaf(&KINDS, leaf).unwrap())
            .collect();
        let mut liar = Node::join(&nodes[0], &nodes[1]).unwrap();
        liar.partials[0] = Partial::Sum(Some(Acc {
            value: Dec::int(1003),
            inexact: false,
        }));
        liar.mass = 2_000_000_000;
        let right = Node::join(&nodes[2], &nodes[3]).unwrap();
        let top = Node {
            hash: digest(&[&[0x01], &liar.bytes(), &right.bytes()]),
            partials: combine_all(&liar.partials, &right.partials).unwrap(),
            mass: liar.mass + right.mass,
            leaves: 4,
        };
        let sealed = seal(&top, 4);
        // Under the liar the climb computes the honest parent, and the hash differs.
        let under = climb(
            nodes[0].clone(),
            0,
            4,
            &[
                Sibling {
                    hash: nodes[1].hash,
                    partials: nodes[1].partials.clone(),
                    mass: nodes[1].mass,
                },
                Sibling {
                    hash: right.hash,
                    partials: right.partials.clone(),
                    mass: right.mass,
                },
            ],
        )
        .unwrap();
        assert_ne!(under.sealed, sealed);
        // Beside it, the liar is a sibling whose stated partials the hash binds: that opening
        // is consistent, which is why the sample must reach the leaves under the liar.
        let beside = climb(
            nodes[2].clone(),
            2,
            4,
            &[
                Sibling {
                    hash: nodes[3].hash,
                    partials: nodes[3].partials.clone(),
                    mass: nodes[3].mass,
                },
                Sibling {
                    hash: liar.hash,
                    partials: liar.partials.clone(),
                    mass: liar.mass,
                },
            ],
        )
        .unwrap();
        assert_eq!(beside.sealed, sealed);
        // The lie weighs on the total, so a draw by amount lands on it in proportion.
        assert_eq!(top.mass, 2_000_000_000 + 7_000_000);
    }

    #[test]
    fn a_node_cannot_state_a_sum_larger_than_the_mass_beneath_it() {
        let (tree, leaves) = tree(4);
        let node = Node::of_leaf(&KINDS, &leaves[0]).unwrap();
        let mut path = tree.path(0);
        path[0].partials[0] = Partial::Sum(Some(Acc {
            value: Dec::int(1_000_000),
            inexact: false,
        }));
        let error = climb(node, 0, 4, &path).unwrap_err();
        assert!(error.0.contains("states a sum of 1000000"), "{}", error.0);
    }

    #[test]
    fn a_point_of_the_total_is_covered_by_exactly_the_leaf_that_find_names() {
        for count in 1..=17 {
            let (tree, leaves) = tree(count);
            let total = tree.root().mass;
            for point in (0..total).step_by(499_999) {
                let index = tree.find(point).unwrap();
                let node = Node::of_leaf(&KINDS, &leaves[index]).unwrap();
                let climbed = climb(node, index as u64, count as u64, &tree.path(index)).unwrap();
                climbed.covers(point).unwrap();
                // Any other leaf's climb refuses the point.
                for (other, leaf) in leaves.iter().enumerate() {
                    if other == index {
                        continue;
                    }
                    let node = Node::of_leaf(&KINDS, leaf).unwrap();
                    let climbed =
                        climb(node, other as u64, count as u64, &tree.path(other)).unwrap();
                    assert!(climbed.covers(point).is_err(), "{point} {index} {other}");
                }
            }
            assert!(tree.find(total).is_none());
        }
    }

    #[test]
    fn min_max_avg_combine() {
        let kinds = [Kind::Min, Kind::Max, Kind::Avg];
        let share = |n: i128| vec![Value::int(n), Value::int(n), Value::int(n)];
        let mut acc: Option<Partials> = None;
        for n in [3, -2, 8, 5] {
            let leaf = Leaf {
                rows: vec![],
                shares: share(n),
                salt: vec![],
            };
            let p = leaf_partials(&kinds, &leaf).unwrap();
            acc = Some(match acc {
                None => p,
                Some(a) => combine_all(&a, &p).unwrap(),
            });
        }
        let acc = acc.unwrap();
        assert_eq!(acc[0].result().unwrap().0, Value::int(-2));
        assert_eq!(acc[1].result().unwrap().0, Value::int(8));
        assert_eq!(
            acc[2].result().unwrap().0,
            Value::Num(Dec::parse("3.5").unwrap())
        );
    }

    #[test]
    fn a_leaf_weighs_what_it_states_and_a_count_alone_weighs_one() {
        let shares = [Value::Num(Dec::parse("-2.5").unwrap()), Value::int(1)];
        assert_eq!(leaf_mass(&KINDS, &shares).unwrap(), 2_500_000);
        assert_eq!(
            leaf_mass(&[Kind::Count, Kind::Min], &[Value::int(1), Value::int(5)]).unwrap(),
            1
        );
        let tiny = [Value::Num(Dec::parse("0.0000001").unwrap()), Value::int(1)];
        assert_eq!(leaf_mass(&KINDS, &tiny).unwrap(), 1);
    }

    #[test]
    fn partials_survive_json() {
        let kinds = [Kind::Sum, Kind::Count, Kind::Avg, Kind::Min, Kind::Max];
        let leaf = Leaf {
            rows: vec![],
            shares: vec![Value::int(4); 5],
            salt: vec![],
        };
        for (kind, partial) in kinds.iter().zip(leaf_partials(&kinds, &leaf).unwrap()) {
            assert_eq!(
                Partial::from_json(*kind, &partial.to_json()).unwrap(),
                partial
            );
        }
    }
}

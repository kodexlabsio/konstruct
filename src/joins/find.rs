//! The search for joins among many columns: which pairs to compare, and how each is judged.

use std::sync::atomic::{AtomicUsize, Ordering};

use super::{Containment, Sketch, containment};

/// A column to search among: where it is and what is known of its values.
#[derive(Debug)]
pub struct Column {
    /// The relation it belongs to, as the graph keys it (`warehouse.main.orders`).
    pub table: String,
    pub name: String,
    pub sketch: Sketch,
}

/// What the search is asked to find.
#[derive(Clone, Debug)]
pub struct Options {
    /// The least containment estimate that is reported.
    pub min_containment: f64,
    /// The least share of distinct values among rows that makes a column a key.
    pub key_uniqueness: f64,
    /// The fewest distinct values a referring column has.
    pub min_distinct: f64,
    /// Whether names add to the score; the data alone decides what is compared either way.
    pub use_names: bool,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            min_containment: 0.95,
            key_uniqueness: 0.98,
            min_distinct: 2.0,
            use_names: true,
        }
    }
}

/// What the search did, stage by stage.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Stats {
    pub columns: usize,
    /// Columns that hold values of a kind joins are made on and could refer to a key.
    pub referring: usize,
    pub keys: usize,
    /// Pairs of the same value class, referring column against key.
    pub pairs: u64,
    /// Pairs left after the cardinality and range tests.
    pub after_cardinality: u64,
    /// Pairs left after a look at a few hashes.
    pub after_probe: u64,
    /// Pairs whose containment was computed from the whole sketches.
    pub compared: u64,
}

/// A join the data supports.
#[derive(Clone, Debug)]
pub struct Join {
    /// The referring column and the key it refers to, as indexes of the columns searched.
    pub referring: usize,
    pub key: usize,
    /// The share of the referring column's distinct values in the key.
    pub containment: Containment,
    /// The share of the key's distinct values in the referring column; 1 for a one-to-one join.
    pub coverage: Option<f64>,
    /// `many-to-one` or `one-to-one`.
    pub cardinality: &'static str,
    /// How much the names agree, from 0 to 1.
    pub affinity: f64,
    /// From 0 to 1; what the confidence is read from.
    pub score: f64,
    /// `high`, `medium` or `low`.
    pub confidence: &'static str,
    /// The key's rows stopped at the row limit, so it may lack values the referring column holds.
    pub key_truncated: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Class {
    Integer,
    Text,
}

fn class(sketch: &Sketch) -> Option<Class> {
    if sketch.rows() == 0 {
        None
    } else if sketch.is_integer() {
        Some(Class::Integer)
    } else {
        Some(Class::Text)
    }
}

/// The part of a table's key that follows its last dot.
fn last_part(table: &str) -> &str {
    table.rsplit('.').next().unwrap_or(table)
}

fn tokens(name: &str) -> Vec<String> {
    name.split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| !t.is_empty())
        .map(str::to_ascii_lowercase)
        .collect()
}

fn singular(word: &str) -> String {
    if let Some(stem) = word.strip_suffix("ies") {
        format!("{stem}y")
    } else if word.ends_with("ss") || !word.ends_with('s') {
        word.to_owned()
    } else {
        word[..word.len() - 1].to_owned()
    }
}

fn generic(word: &str) -> bool {
    matches!(
        word,
        "id" | "key" | "code" | "no" | "num" | "number" | "uuid"
    )
}

/// How much the names of a referring column and of a key, with its table, agree: 1 for
/// `customer_id` and `customers.id` or `customer_id`, 0.9 for `o_custkey` and `c_custkey`, 0.5
/// for `buyer_id` and `customers.id`, 0.4 for any other shared word, 0 for none.
pub fn affinity(referring: &str, key_table: &str, key: &str) -> f64 {
    let (r, k) = (tokens(referring), tokens(key));
    let table: Vec<String> = tokens(last_part(key_table))
        .iter()
        .map(|t| singular(t))
        .collect();
    if r.is_empty() || k.is_empty() {
        return 0.0;
    }
    if r == k && !(k.len() == 1 && generic(&k[0])) {
        return 1.0;
    }
    if r.len() > k.len() && r.ends_with(&k) {
        let prefix = &r[..r.len() - k.len()];
        let prefix: Vec<String> = prefix.iter().map(|t| singular(t)).collect();
        if !table.is_empty() && table.ends_with(&prefix) {
            return 1.0;
        }
        if k.len() == 1 && generic(&k[0]) {
            return 0.5;
        }
    }
    // A prefix that abbreviates the table (`o_custkey`, `c_custkey`): the same name after it.
    if r.len() > 1 && k.len() > 1 && r[1..] == k[1..] && !generic(&r[r.len() - 1]) {
        return 0.9;
    }
    if r.iter().any(|t| !generic(t) && k.contains(t)) {
        return 0.4;
    }
    0.0
}

/// The score of a join from the evidence: the lower end of the containment interval, how much
/// distinct evidence the referring column offers (a few small numbers fit any dense key by
/// chance), and the names.
fn score(c: &Containment, referring_distinct: f64, affinity: f64, truncated: bool) -> f64 {
    let strength = (referring_distinct.max(1.0).ln() / 50f64.ln()).min(1.0);
    let mut score = c.low * (0.5 + 0.5 * strength) * (0.55 + 0.45 * affinity);
    if truncated {
        score *= 0.7;
    }
    score
}

fn label(score: f64) -> &'static str {
    if score >= 0.8 {
        "high"
    } else if score >= 0.5 {
        "medium"
    } else {
        "low"
    }
}

/// The hashes of `a` that `b` holds, among the `PROBE` smallest of `a` that `b` can judge.
const PROBE: usize = 32;
/// Misses a probe allows beyond the share the containment threshold allows, for sampling noise.
const PROBE_SLACK: f64 = 6.0;

fn probe_passes(a: &Sketch, b: &Sketch, min_containment: f64) -> bool {
    let limit = match (!a.is_exact()).then(|| a.hashes().last()).flatten() {
        Some(&x) => match (!b.is_exact()).then(|| b.hashes().last()).flatten() {
            Some(&y) => x.min(y),
            None => x,
        },
        None => match (!b.is_exact()).then(|| b.hashes().last()).flatten() {
            Some(&y) => y,
            None => u64::MAX,
        },
    };
    let (mut tested, mut misses) = (0usize, 0usize);
    for &h in a.hashes().iter().take(PROBE) {
        if h > limit {
            break;
        }
        tested += 1;
        if b.hashes().binary_search(&h).is_err() {
            misses += 1;
        }
    }
    (misses as f64) <= tested as f64 * (1.0 - min_containment) + PROBE_SLACK
}

/// Compares every referring column against every key of its class and returns the joins the
/// data supports, best first, with what each stage kept.
pub fn find(columns: &[Column], options: &Options) -> (Vec<Join>, Stats) {
    let classes: Vec<Option<Class>> = columns.iter().map(|c| class(&c.sketch)).collect();
    let keys: Vec<usize> = (0..columns.len())
        .filter(|&i| {
            let s = &columns[i].sketch;
            classes[i].is_some() && s.distinct() >= 2.0 && s.uniqueness() >= options.key_uniqueness
        })
        .collect();
    let referring: Vec<usize> = (0..columns.len())
        .filter(|&i| classes[i].is_some() && columns[i].sketch.distinct() >= options.min_distinct)
        .collect();
    let mut stats = Stats {
        columns: columns.len(),
        referring: referring.len(),
        keys: keys.len(),
        ..Stats::default()
    };

    let next = AtomicUsize::new(0);
    let workers = std::thread::available_parallelism()
        .map_or(1, usize::from)
        .min(8)
        .min(referring.len().max(1));
    let results: Vec<(Vec<Join>, Stats)> = std::thread::scope(|scope| {
        let handles: Vec<_> = (0..workers)
            .map(|_| {
                scope.spawn(|| {
                    let mut found = Vec::new();
                    let mut stats = Stats::default();
                    loop {
                        let at = next.fetch_add(1, Ordering::Relaxed);
                        let Some(&a) = referring.get(at) else { break };
                        for &b in &keys {
                            judge(columns, &classes, a, b, options, &mut found, &mut stats);
                        }
                    }
                    (found, stats)
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().expect("a worker of the join search panicked"))
            .collect()
    });
    let mut joins = Vec::new();
    for (found, part) in results {
        joins.extend(found);
        stats.pairs += part.pairs;
        stats.after_cardinality += part.after_cardinality;
        stats.after_probe += part.after_probe;
        stats.compared += part.compared;
    }
    drop_mirrors(&mut joins, columns);
    joins.sort_by(|x, y| {
        y.score.total_cmp(&x.score).then_with(|| {
            let name = |j: &Join| {
                (
                    columns[j.referring].table.as_str(),
                    columns[j.referring].name.as_str(),
                    columns[j.key].table.as_str(),
                    columns[j.key].name.as_str(),
                )
            };
            name(x).cmp(&name(y))
        })
    });
    (joins, stats)
}

fn judge(
    columns: &[Column],
    classes: &[Option<Class>],
    a: usize,
    b: usize,
    options: &Options,
    found: &mut Vec<Join>,
    stats: &mut Stats,
) {
    if a == b || classes[a] != classes[b] {
        return;
    }
    let (ca, cb) = (&columns[a], &columns[b]);
    let (sa, sb) = (&ca.sketch, &cb.sketch);
    stats.pairs += 1;
    let a_unique = sa.uniqueness() >= options.key_uniqueness;
    // Two unique columns of one table are one column under two names, not a join.
    if ca.table == cb.table && a_unique {
        return;
    }
    // A column holds no more distinct values than the part of it that the other contains, within
    // the error of the estimates.
    let slack = if sa.is_exact() && sb.is_exact() {
        1.0
    } else {
        1.0 + 3.0 * sa.distinct_error().max(sb.distinct_error())
    };
    if sa.distinct() * options.min_containment > sb.distinct() * slack + 0.5 {
        return;
    }
    // Ranges that do not meet share no value; the range of a column is exact whatever its sketch.
    if let (Some((alo, ahi)), Some((blo, bhi))) = (sa.range(), sb.range())
        && !sb.is_truncated()
        && (ahi < blo || alo > bhi)
    {
        return;
    }
    stats.after_cardinality += 1;
    if !probe_passes(sa, sb, options.min_containment) {
        return;
    }
    stats.after_probe += 1;
    stats.compared += 1;
    let Some(c) = containment(sa, sb) else { return };
    if c.estimate < options.min_containment {
        return;
    }
    let b_unique = sb.uniqueness() >= options.key_uniqueness;
    let coverage = containment(sb, sa).map(|c| c.estimate);
    let affinity = if options.use_names {
        affinity(&ca.name, &cb.table, &cb.name)
    } else {
        0.0
    };
    let truncated = sb.is_truncated() && !sa.is_truncated();
    let value = score(&c, sa.distinct(), affinity, truncated);
    found.push(Join {
        referring: a,
        key: b,
        containment: c,
        coverage,
        cardinality: if a_unique && b_unique {
            "one-to-one"
        } else {
            "many-to-one"
        },
        affinity,
        score: value,
        confidence: label(value),
        key_truncated: truncated,
    });
}

/// Of a pair that refers both ways (two unique columns holding the same values) keeps the
/// direction the names favour, then the table name's order.
fn drop_mirrors(joins: &mut Vec<Join>, columns: &[Column]) {
    use std::collections::HashMap;
    let mut best: HashMap<(usize, usize), usize> = HashMap::new();
    for (i, j) in joins.iter().enumerate() {
        let pair = (j.referring.min(j.key), j.referring.max(j.key));
        match best.get(&pair) {
            None => {
                best.insert(pair, i);
            }
            Some(&other) => {
                let o = &joins[other];
                let name = |j: &Join| (columns[j.key].table.clone(), columns[j.key].name.clone());
                let wins = (j.affinity, std::cmp::Reverse(name(j)))
                    > (o.affinity, std::cmp::Reverse(name(o)));
                if wins {
                    best.insert(pair, i);
                }
            }
        }
    }
    let keep: std::collections::HashSet<usize> = best.into_values().collect();
    let mut at = 0;
    joins.retain(|_| {
        at += 1;
        keep.contains(&(at - 1))
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn column(table: &str, name: &str, values: impl IntoIterator<Item = u64>) -> Column {
        let text: Vec<String> = values.into_iter().map(|v| v.to_string()).collect();
        Column {
            table: table.to_owned(),
            name: name.to_owned(),
            sketch: Sketch::of(2048, text.iter().map(String::as_str)),
        }
    }

    #[test]
    fn names_agree_by_the_conventions_of_keys() {
        assert_eq!(affinity("customer_id", "db.main.customers", "id"), 1.0);
        assert_eq!(
            affinity("customer_id", "db.main.customers", "customer_id"),
            1.0
        );
        assert_eq!(affinity("o_custkey", "db.main.customer", "c_custkey"), 0.9);
        assert_eq!(affinity("buyer_id", "db.main.customers", "id"), 0.5);
        assert_eq!(affinity("id", "db.main.customers", "id"), 0.0);
        assert_eq!(affinity("status", "db.main.customers", "id"), 0.0);
    }

    #[test]
    fn a_foreign_key_is_found_and_a_coincidence_of_ranges_is_not() {
        let columns = [
            column("db.main.customers", "id", 1..=1000),
            column("db.main.orders", "id", 1..=5000),
            column(
                "db.main.orders",
                "customer_id",
                (0..5000).map(|i| 1 + i % 900),
            ),
            column("db.main.orders", "status", (0..5000).map(|i| 1 + i % 3)),
            column(
                "db.main.payments",
                "order_id",
                (0..8000).map(|i| 1 + i % 5000),
            ),
        ];
        let (joins, stats) = find(&columns, &Options::default());
        let named: Vec<_> = joins
            .iter()
            .map(|j| {
                format!(
                    "{}.{}->{}.{}",
                    columns[j.referring].table.rsplit('.').next().unwrap(),
                    columns[j.referring].name,
                    columns[j.key].table.rsplit('.').next().unwrap(),
                    columns[j.key].name
                )
            })
            .collect();
        assert!(
            named.contains(&"orders.customer_id->customers.id".to_owned()),
            "{named:?}"
        );
        assert!(
            named.contains(&"payments.order_id->orders.id".to_owned()),
            "{named:?}"
        );
        // customers.id is inside orders.id as well: found, but the names favour the other.
        let by_names = joins
            .iter()
            .find(|j| columns[j.referring].name == "customer_id")
            .unwrap();
        assert_eq!(by_names.cardinality, "many-to-one");
        assert!(by_names.containment.exact);
        assert_eq!(by_names.confidence, "high");
        assert!(stats.compared <= stats.pairs);
        assert_eq!(stats.keys, 2);
    }

    #[test]
    fn a_column_with_values_outside_the_key_is_not_a_join() {
        let columns = [
            column("db.main.customers", "id", 1..=1000),
            column(
                "db.main.orders",
                "customer_id",
                (0..3000).map(|i| 1 + i % 1500),
            ),
        ];
        let (joins, _) = find(&columns, &Options::default());
        assert!(joins.is_empty());
        let loose = Options {
            min_containment: 0.5,
            ..Options::default()
        };
        assert_eq!(find(&columns, &loose).0.len(), 1);
    }

    #[test]
    fn two_unique_columns_with_the_same_values_are_one_join_in_one_direction() {
        let columns = [
            column("db.main.users", "id", 1..=500),
            column("db.main.profiles", "user_id", 1..=500),
        ];
        let (joins, _) = find(&columns, &Options::default());
        assert_eq!(joins.len(), 1);
        assert_eq!(joins[0].cardinality, "one-to-one");
        assert_eq!(columns[joins[0].key].name, "id");
    }

    #[test]
    fn text_keys_join_text_and_never_integers() {
        let text = |table: &str, name: &str, n: u64, wrap: u64| {
            let values: Vec<String> = (0..n).map(|i| format!("k{}", i % wrap)).collect();
            Column {
                table: table.to_owned(),
                name: name.to_owned(),
                sketch: Sketch::of(2048, values.iter().map(String::as_str)),
            }
        };
        let columns = [
            text("db.main.skus", "sku", 300, 300),
            text("db.main.lines", "sku", 900, 250),
            column("db.main.orders", "id", 1..=300),
        ];
        let (joins, _) = find(&columns, &Options::default());
        assert_eq!(joins.len(), 1);
        assert_eq!(columns[joins[0].referring].table, "db.main.lines");
    }
}

//! Drawing the rows of a twin from its plan and parameters.
//!
//! Each column is a pure function of its stream and the row number, so columns are built in
//! parallel by chunks of rows and the same seed gives the same twin whatever the thread count.
//! Keys are sequential, so a foreign key needs only the size and start of the table it points
//! at, never its rows.

use std::collections::HashMap;

use super::plan::{
    Column as PlanColumn, KeyText, Measure, Number, Param, ParamKind, Plan, Shape, Spec, Table,
};
use super::rng::Stream;

/// What a column holds once drawn.
#[derive(Clone, Debug, PartialEq)]
pub enum Data {
    /// Key numbers, written as `prefix` and the number padded to `width` when `text` is set.
    Ids {
        values: Vec<i64>,
        text: Option<KeyText>,
    },
    Int(Vec<i64>),
    /// Fixed-point: the value times ten to the `scale`.
    Decimal {
        scale: u8,
        units: Vec<i64>,
    },
    Float(Vec<f64>),
    Dict {
        codes: Vec<u32>,
        dict: Vec<String>,
    },
    Pattern {
        prefix: String,
        indexes: Vec<u32>,
    },
    Flag(Vec<u8>),
    /// Days since 1970-01-01.
    Day(Vec<i32>),
    /// Seconds since 1970-01-01 00:00:00.
    Moment(Vec<i64>),
}

#[derive(Clone, Debug, PartialEq)]
pub struct Drawn {
    pub name: String,
    pub data: Data,
    /// One byte per row, 1 where the value is NULL; absent when no row is.
    pub nulls: Option<Vec<u8>>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct DrawnTable {
    pub name: String,
    pub rows: u64,
    pub columns: Vec<Drawn>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Twin {
    pub tables: Vec<DrawnTable>,
}

/// The parameters decoded: a row multiplier per table, a shift per column, a weight per value.
struct Decoded {
    rows: Vec<f64>,
    shift: HashMap<(usize, usize), f64>,
    weights: HashMap<(usize, usize), Vec<f64>>,
}

fn decode(plan: &Plan, params: &[Param], theta: &[f64]) -> Result<Decoded, String> {
    if params.len() != theta.len() {
        return Err(format!(
            "{} parameters were given and the plan has {}",
            theta.len(),
            params.len()
        ));
    }
    let mut rows = vec![1.0; plan.tables.len()];
    let mut shift = HashMap::new();
    let mut weights: HashMap<(usize, usize), Vec<f64>> = HashMap::new();
    for (param, &value) in params.iter().zip(theta) {
        if !value.is_finite() || value <= 0.0 {
            return Err(format!(
                "{} is {value}, and a parameter is a number above 0",
                param.name
            ));
        }
        match param.kind {
            ParamKind::Rows { table } => rows[table] = value,
            ParamKind::Shift { table, column } => {
                shift.insert((table, column), value);
            }
            ParamKind::Weight {
                table,
                column,
                value: v,
            } => {
                let Spec::Category { values, .. } = &plan.tables[table].columns[column].spec else {
                    return Err(format!("{} is not a category", param.name));
                };
                weights
                    .entry((table, column))
                    .or_insert_with(|| vec![1.0; values.len()])[v] = value;
            }
        }
    }
    Ok(Decoded {
        rows,
        shift,
        weights,
    })
}

/// How many rows each table has at `theta` and `scale` (a pilot is a fraction of the whole).
pub fn row_counts(plan: &Plan, theta: &[f64], scale: f64) -> Result<Vec<u64>, String> {
    let params = plan.params();
    let decoded = decode(plan, &params, theta)?;
    if !scale.is_finite() || scale <= 0.0 {
        return Err("the scale is not a number above 0".to_string());
    }
    plan.tables
        .iter()
        .zip(&decoded.rows)
        .map(|(table, factor)| {
            let wanted = (table.rows as f64 * factor * scale).round();
            if wanted > 4.0e9 {
                Err(format!(
                    "table {} would have {wanted:e} rows, more than a twin may",
                    table.name
                ))
            } else {
                Ok((wanted as u64).max(1))
            }
        })
        .collect()
}

/// Rows past which a table is built on several threads.
const PARALLEL_FROM: usize = 65_536;

/// Fill a vector of `n` values from `f(row)`, on as many threads as there are cores (up to
/// four) when `n` is large. Each thread fills its own chunk, so the result is the same as a
/// sequential fill.
fn fill<T: Send + Default + Clone>(n: usize, f: impl Fn(u64) -> T + Sync) -> Vec<T> {
    let mut out = vec![T::default(); n];
    let threads = if n < PARALLEL_FROM {
        1
    } else {
        std::thread::available_parallelism()
            .map_or(1, usize::from)
            .min(4)
    };
    if threads == 1 {
        for (i, slot) in out.iter_mut().enumerate() {
            *slot = f(i as u64);
        }
        return out;
    }
    let chunk = n.div_ceil(threads);
    std::thread::scope(|scope| {
        for (c, part) in out.chunks_mut(chunk).enumerate() {
            let f = &f;
            scope.spawn(move || {
                let base = (c * chunk) as u64;
                for (i, slot) in part.iter_mut().enumerate() {
                    *slot = f(base + i as u64);
                }
            });
        }
    });
    out
}

/// Draw the whole twin.
pub fn generate(plan: &Plan, theta: &[f64], scale: f64) -> Result<Twin, String> {
    let params = plan.params();
    let decoded = decode(plan, &params, theta)?;
    let counts = row_counts(plan, theta, scale)?;
    let mut tables = Vec::with_capacity(plan.tables.len());
    for (t, table) in plan.tables.iter().enumerate() {
        let rows =
            usize::try_from(counts[t]).map_err(|_| "a table has too many rows".to_string())?;
        let mut columns = Vec::with_capacity(table.columns.len());
        for (c, column) in table.columns.iter().enumerate() {
            columns.push(draw_column(
                plan, &counts, &decoded, table, t, c, column, rows,
            )?);
        }
        tables.push(DrawnTable {
            name: table.name.clone(),
            rows: counts[t],
            columns,
        });
    }
    let mut twin = Twin { tables };
    apply_conserves(plan, &mut twin)?;
    apply_orders(plan, &mut twin);
    Ok(twin)
}

#[allow(clippy::too_many_arguments)]
fn draw_column(
    plan: &Plan,
    counts: &[u64],
    decoded: &Decoded,
    table: &Table,
    t: usize,
    c: usize,
    column: &PlanColumn,
    rows: usize,
) -> Result<Drawn, String> {
    let stream = Stream::new(plan.seed, &table.name, &column.name);
    let nulls = null_mask(stream.purpose(1), column.nulls, rows);
    let data = match &column.spec {
        Spec::Key { start, text } => {
            let start = *start;
            Data::Ids {
                values: fill(rows, move |i| start + i as i64),
                text: text.clone(),
            }
        }
        Spec::Foreign {
            table: p,
            column: k,
            skew,
            cover,
        } => {
            let parent = &plan.tables[*p];
            let Spec::Key { start, text } = &parent.columns[*k].spec else {
                return Err(format!(
                    "{}.{} does not point at a key",
                    table.name, column.name
                ));
            };
            let n = counts[*p];
            let (start, skew) = (*start, *skew);
            // A covering key gives each parent a child first, in a scrambled order, so a left
            // join to the children leaves no parent without one.
            let step = coprime_step(n);
            let covering = *cover && rows as u64 >= n;
            let values = fill(rows, move |i| {
                let at = if covering && i < n {
                    (i as u128 * u128::from(step) % u128::from(n)) as u64
                } else if skew <= 1.0 {
                    stream.below(i, n)
                } else {
                    ((n as f64 * stream.unit(i).powf(skew)) as u64).min(n - 1)
                };
                start + at as i64
            });
            Data::Ids {
                values,
                text: text.clone(),
            }
        }
        Spec::Category { values, .. } => {
            let multipliers = decoded.weights.get(&(t, c));
            let cdf = cumulative(
                values
                    .iter()
                    .enumerate()
                    .map(|(v, (_, w))| w * multipliers.map_or(1.0, |m| m[v])),
            );
            let codes = fill(rows, move |i| pick(&cdf, stream.unit(i)) as u32);
            Data::Dict {
                codes,
                dict: values.iter().map(|(v, _)| v.clone()).collect(),
            }
        }
        Spec::Measure(measure) => {
            let shift = decoded.shift.get(&(t, c)).copied().unwrap_or(1.0);
            draw_measure(measure, stream, shift, rows)
        }
        Spec::Day { monotone } => {
            let days = day_cdf(plan);
            let (start, monotone, n) = (plan.start_day, *monotone, rows as u64);
            let values = fill(rows, move |i| {
                let u = if monotone {
                    (i as f64 + stream.unit(i)) / n as f64
                } else {
                    stream.unit(i)
                };
                (start + pick(&days, u.min(1.0 - 1e-12)) as i64) as i32
            });
            Data::Day(values)
        }
        Spec::Moment { monotone } => {
            let days = day_cdf(plan);
            let hours = cumulative(plan.hours.iter().copied());
            let (start, monotone, n) = (plan.start_day, *monotone, rows as u64);
            let values = fill(rows, move |i| {
                let u = if monotone {
                    (i as f64 + stream.unit(i)) / n as f64
                } else {
                    stream.unit(i)
                };
                let day = start + pick(&days, u.min(1.0 - 1e-12)) as i64;
                let within = stream.purpose(2);
                let hour = pick(&hours, within.unit(i)) as i64;
                day * 86_400 + hour * 3_600 + within.below(i.wrapping_add(1 << 40), 3_600) as i64
            });
            Data::Moment(values)
        }
        Spec::Text {
            prefix,
            cardinality,
        } => {
            let card = *cardinality;
            Data::Pattern {
                prefix: prefix.clone(),
                indexes: fill(rows, move |i| stream.below(i, card) as u32),
            }
        }
        Spec::Flag { p_true } => {
            let p = *p_true;
            Data::Flag(fill(rows, move |i| u8::from(stream.unit(i) < p)))
        }
    };
    Ok(Drawn {
        name: column.name.clone(),
        data,
        nulls,
    })
}

/// A step coprime with `n`, so `i * step % n` visits every residue once in `n` steps.
fn coprime_step(n: u64) -> u64 {
    fn gcd(a: u64, b: u64) -> u64 {
        if b == 0 { a } else { gcd(b, a % b) }
    }
    let mut step = (n as f64 * 0.618_033_988_75) as u64 | 1;
    while step > 1 && gcd(step, n) != 1 {
        step -= 1;
    }
    step.max(1)
}

fn null_mask(stream: Stream, rate: f64, rows: usize) -> Option<Vec<u8>> {
    (rate > 0.0).then(|| fill(rows, move |i| u8::from(stream.unit(i) < rate)))
}

/// The running sum of `weights`, normalised so the last is 1.
fn cumulative(weights: impl Iterator<Item = f64>) -> Vec<f64> {
    let mut running = 0.0;
    let mut out: Vec<f64> = weights
        .map(|w| {
            running += w.max(0.0);
            running
        })
        .collect();
    if running > 0.0 {
        for slot in &mut out {
            *slot /= running;
        }
    }
    out
}

/// The index whose share of the cumulative distribution holds `u`.
fn pick(cdf: &[f64], u: f64) -> usize {
    cdf.partition_point(|&edge| edge <= u).min(cdf.len() - 1)
}

/// The cumulative share of each day of the period, from the weekday weights.
fn day_cdf(plan: &Plan) -> Vec<f64> {
    cumulative((0..i64::from(plan.days)).map(|d| {
        // 1970-01-01 was a Thursday; Monday is 0.
        let weekday = (plan.start_day + d + 3).rem_euclid(7) as usize;
        plan.weekly[weekday]
    }))
}

fn draw_measure(measure: &Measure, stream: Stream, shift: f64, rows: usize) -> Data {
    let Measure {
        shape,
        number,
        hard_min,
        hard_max,
    } = *measure;
    let (lo, hi) = (
        hard_min.unwrap_or(f64::NEG_INFINITY),
        hard_max.unwrap_or(f64::INFINITY),
    );
    let value = move |i: u64| -> f64 {
        let base = match shape {
            Shape::Uniform { min, max } => min + (max - min) * stream.unit(i),
            Shape::LogNormal { mean, sigma } => {
                mean * (sigma * stream.normal(i) - sigma * sigma / 2.0).exp()
            }
        };
        (base * shift).clamp(lo, hi)
    };
    match number {
        Number::Int => Data::Int(fill(rows, move |i| value(i).round() as i64)),
        Number::Decimal(scale) => {
            let factor = 10f64.powi(i32::from(scale));
            Data::Decimal {
                scale,
                units: fill(rows, move |i| (value(i) * factor).round() as i64),
            }
        }
        Number::Float => Data::Float(fill(rows, value)),
    }
}

/// Where each key value is in a table: by arithmetic when the keys run on from the first, and by a
/// map once rows have been taken out or added.
pub(crate) struct KeyIndex {
    first: i64,
    len: usize,
    map: Option<HashMap<i64, usize>>,
}

impl KeyIndex {
    pub(crate) fn new(keys: &[i64]) -> Self {
        let first = keys.first().copied().unwrap_or(0);
        let run = keys
            .iter()
            .enumerate()
            .all(|(i, &k)| k == first.wrapping_add(i as i64));
        KeyIndex {
            first,
            len: keys.len(),
            map: (!run).then(|| keys.iter().enumerate().map(|(i, &k)| (k, i)).collect()),
        }
    }

    pub(crate) fn len(&self) -> usize {
        self.len
    }

    pub(crate) fn get(&self, key: i64) -> Option<usize> {
        match &self.map {
            Some(map) => map.get(&key).copied(),
            None => usize::try_from(key.wrapping_sub(self.first))
                .ok()
                .filter(|&at| at < self.len),
        }
    }
}

/// Make each conserved parent column the total of its children: `factor * sum(child)` per row.
pub(crate) fn apply_conserves(plan: &Plan, twin: &mut Twin) -> Result<(), String> {
    for conserve in &plan.conserves {
        let (pt, pc) = conserve.parent;
        let (kt, kc) = conserve.child_key;
        let (_, vc) = conserve.child_value;
        let Spec::Foreign {
            column: parent_key, ..
        } = plan.tables[kt].columns[kc].spec
        else {
            return Err("a conservation's child_key is not a foreign key".to_string());
        };
        let parent_keys = match &twin.tables[pt].columns[parent_key].data {
            Data::Ids { values, .. } => KeyIndex::new(values),
            _ => return Err("a conservation's parent has no key".to_string()),
        };
        let parents = parent_keys.len();
        let keys: Vec<i64> = match &twin.tables[kt].columns[kc].data {
            Data::Ids { values, .. } => values.clone(),
            _ => return Err("a conservation's child_key was not drawn as keys".to_string()),
        };
        let child_nulls = twin.tables[kt].columns[kc].nulls.clone();
        let value_nulls = twin.tables[kt].columns[vc].nulls.clone();
        let live = |row: usize| {
            child_nulls.as_ref().is_none_or(|n| n[row] == 0)
                && value_nulls.as_ref().is_none_or(|n| n[row] == 0)
        };
        let total = |sum: f64| (sum * conserve.factor).max(0.0);
        let data = match &twin.tables[kt].columns[vc].data {
            Data::Int(v) | Data::Decimal { units: v, .. } => {
                let mut sums = vec![0i128; parents];
                for (row, (&k, &x)) in keys.iter().zip(v).enumerate() {
                    if let (true, Some(at)) = (live(row), parent_keys.get(k)) {
                        sums[at] += i128::from(x);
                    }
                }
                let scaled = |s: i128| total(s as f64).round() as i64;
                match &twin.tables[pt].columns[pc].data {
                    Data::Int(_) => Data::Int(sums.iter().map(|&s| scaled(s)).collect()),
                    Data::Decimal { scale, .. } => {
                        // The child's units and the parent's may differ in scale.
                        let from = match &twin.tables[kt].columns[vc].data {
                            Data::Decimal { scale, .. } => *scale,
                            _ => 0,
                        };
                        let ratio = 10f64.powi(i32::from(*scale) - i32::from(from));
                        Data::Decimal {
                            scale: *scale,
                            units: sums
                                .iter()
                                .map(|&s| (total(s as f64) * ratio).round() as i64)
                                .collect(),
                        }
                    }
                    _ => Data::Float(sums.iter().map(|&s| total(s as f64)).collect()),
                }
            }
            Data::Float(v) => {
                let mut sums = vec![0.0f64; parents];
                for (row, (&k, &x)) in keys.iter().zip(v).enumerate() {
                    if let (true, Some(at)) = (live(row), parent_keys.get(k)) {
                        sums[at] += x;
                    }
                }
                match &twin.tables[pt].columns[pc].data {
                    Data::Decimal { scale, .. } => {
                        let factor = 10f64.powi(i32::from(*scale));
                        Data::Decimal {
                            scale: *scale,
                            units: sums
                                .iter()
                                .map(|&s| (total(s) * factor).round() as i64)
                                .collect(),
                        }
                    }
                    Data::Int(_) => {
                        Data::Int(sums.iter().map(|&s| total(s).round() as i64).collect())
                    }
                    _ => Data::Float(sums.iter().map(|&s| total(s)).collect()),
                }
            }
            _ => return Err("a conservation's child_value is not numeric".to_string()),
        };
        let parent = &mut twin.tables[pt].columns[pc];
        parent.data = data;
        parent.nulls = None;
    }
    Ok(())
}

/// Swap the two values of each row where `low` is above `high`, so the pair is in order and
/// neither column's values change.
pub(crate) fn apply_orders(plan: &Plan, twin: &mut Twin) {
    for order in &plan.orders {
        let table = &mut twin.tables[order.table];
        let (a, b) = if order.low < order.high {
            let (left, right) = table.columns.split_at_mut(order.high);
            (&mut left[order.low], &mut right[0])
        } else {
            let (left, right) = table.columns.split_at_mut(order.low);
            (&mut right[0], &mut left[order.high])
        };
        match (&mut a.data, &mut b.data) {
            (Data::Day(x), Data::Day(y)) => swap_out_of_order(x, y),
            (Data::Moment(x), Data::Moment(y)) => swap_out_of_order(x, y),
            (Data::Int(x), Data::Int(y)) => swap_out_of_order(x, y),
            (Data::Decimal { units: x, .. }, Data::Decimal { units: y, .. }) => {
                swap_out_of_order(x, y)
            }
            (Data::Float(x), Data::Float(y)) => {
                for (p, q) in x.iter_mut().zip(y.iter_mut()) {
                    if *p > *q {
                        std::mem::swap(p, q);
                    }
                }
            }
            _ => {}
        }
    }
}

fn swap_out_of_order<T: Ord>(low: &mut [T], high: &mut [T]) {
    for (p, q) in low.iter_mut().zip(high.iter_mut()) {
        if *p > *q {
            std::mem::swap(p, q);
        }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) fn shop(customers: u64, orders: u64) -> Plan {
        Plan::from_json(&format!(
            r#"{{"seed":11,"start":"2024-01-01","days":364,"tables":[
              {{"name":"s.customers","rows":{customers},"columns":[
                {{"name":"id","kind":"key"}},
                {{"name":"segment","kind":"category","tunable":true,"values":[{{"value":"retail","weight":3}},{{"value":"trade","weight":1}}]}},
                {{"name":"email","kind":"text","prefix":"person","cardinality":{customers},"null_rate":0.1}}]}},
              {{"name":"s.orders","rows":{orders},"columns":[
                {{"name":"id","kind":"key","prefix":"ORD-","width":8}},
                {{"name":"customer_id","kind":"foreign_key","skew":2.0,"references":{{"table":"s.customers","column":"id"}}}},
                {{"name":"placed","kind":"timestamp","monotone":true}},
                {{"name":"shipped","kind":"timestamp"}},
                {{"name":"total","kind":"measure","type":"decimal","scale":2,"mean":40,"sigma":0.5,"hard_min":0.01}}]}}],
              "orders":[{{"low":["s.orders","placed"],"high":["s.orders","shipped"]}}]}}"#
        ))
        .unwrap()
    }

    pub(crate) fn ones(plan: &Plan) -> Vec<f64> {
        vec![1.0; plan.params().len()]
    }

    #[test]
    fn row_counts_follow_the_row_parameters_and_the_scale() {
        let plan = shop(100, 300);
        let mut theta = ones(&plan);
        assert_eq!(row_counts(&plan, &theta, 1.0).unwrap(), [100, 300]);
        theta[1] = 2.0;
        assert_eq!(row_counts(&plan, &theta, 0.5).unwrap(), [50, 300]);
    }

    #[test]
    fn keys_are_sequential_and_foreign_keys_stay_inside_the_parent() {
        let plan = shop(100, 300);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let Data::Ids { values, .. } = &twin.tables[0].columns[0].data else {
            panic!()
        };
        assert_eq!(values.to_vec(), (1..=100).collect::<Vec<_>>());
        let Data::Ids { values: fk, .. } = &twin.tables[1].columns[1].data else {
            panic!()
        };
        assert!(fk.iter().all(|&v| (1..=100).contains(&v)));
        // A skew of 2 puts more children on the first parents than on the last.
        let head = fk.iter().filter(|&&v| v <= 25).count();
        let tail = fk.iter().filter(|&&v| v > 75).count();
        assert!(head > 2 * tail, "head {head}, tail {tail}");
    }

    #[test]
    fn a_covering_foreign_key_leaves_no_parent_without_a_child() {
        let mut plan = shop(100, 300);
        if let Spec::Foreign { cover, .. } = &mut plan.tables[1].columns[1].spec {
            *cover = true;
        }
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let Data::Ids { values, .. } = &twin.tables[1].columns[1].data else {
            panic!()
        };
        let mut seen = [false; 100];
        for &v in values {
            seen[(v - 1) as usize] = true;
        }
        assert!(seen.iter().all(|&s| s));
    }

    #[test]
    fn the_same_seed_gives_the_same_twin_and_another_gives_another() {
        let plan = shop(200, 500);
        let a = generate(&plan, &ones(&plan), 1.0).unwrap();
        let b = generate(&plan, &ones(&plan), 1.0).unwrap();
        assert_eq!(a, b);
        let mut other = plan.clone();
        other.seed = 12;
        assert_ne!(a, generate(&other, &ones(&other), 1.0).unwrap());
    }

    #[test]
    fn threads_do_not_change_the_rows() {
        let plan = shop(10, PARALLEL_FROM as u64 * 2 + 17);
        let whole = fill(PARALLEL_FROM * 2 + 17, |i| i * 3);
        assert!(whole.iter().enumerate().all(|(i, &v)| v == i as u64 * 3));
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let single: Vec<u32> = match &twin.tables[0].columns[2].data {
            Data::Pattern { indexes, .. } => indexes.clone(),
            _ => panic!(),
        };
        let stream = Stream::new(plan.seed, "s.customers", "email");
        assert!(
            single
                .iter()
                .enumerate()
                .all(|(i, &v)| u64::from(v) == stream.below(i as u64, 10))
        );
    }

    #[test]
    fn category_values_follow_their_weights_and_the_weight_parameters() {
        let plan = shop(20_000, 10);
        let mut theta = ones(&plan);
        let share = |theta: &[f64]| {
            let twin = generate(&plan, theta, 1.0).unwrap();
            let Data::Dict { codes, .. } = &twin.tables[0].columns[1].data else {
                panic!()
            };
            codes.iter().filter(|&&c| c == 0).count() as f64 / codes.len() as f64
        };
        assert!((share(&theta) - 0.75).abs() < 0.02);
        let index = plan
            .params()
            .iter()
            .position(|p| p.name.ends_with("segment=retail]"))
            .unwrap();
        theta[index] = 1.0 / 3.0;
        assert!((share(&theta) - 0.5).abs() < 0.02);
    }

    #[test]
    fn a_measure_follows_its_shift_and_never_leaves_its_hard_bounds() {
        let plan = shop(10, 5_000);
        let mut theta = ones(&plan);
        let mean = |theta: &[f64]| {
            let twin = generate(&plan, theta, 1.0).unwrap();
            let Data::Decimal { units, .. } = &twin.tables[1].columns[4].data else {
                panic!()
            };
            assert!(units.iter().all(|&u| u >= 1));
            units.iter().sum::<i64>() as f64 / units.len() as f64 / 100.0
        };
        let base = mean(&theta);
        assert!((base - 40.0).abs() < 2.0, "{base}");
        let index = plan
            .params()
            .iter()
            .position(|p| p.name == "shift[s.orders.total]")
            .unwrap();
        theta[index] = 2.0;
        assert!((mean(&theta) / base - 2.0).abs() < 0.02);
    }

    #[test]
    fn timestamps_fall_inside_the_period_and_a_monotone_column_never_goes_back() {
        let mut plan = shop(10, 2_000);
        plan.orders.clear();
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let Data::Moment(placed) = &twin.tables[1].columns[2].data else {
            panic!()
        };
        let start = plan.start_day * 86_400;
        assert!(
            placed
                .iter()
                .all(|&s| s >= start && s < start + 364 * 86_400)
        );
        // Within a day the hour is drawn at random, so order holds at the grain of days.
        assert!(
            placed
                .windows(2)
                .all(|w| w[0].div_euclid(86_400) <= w[1].div_euclid(86_400))
        );
        let Data::Moment(shipped) = &twin.tables[1].columns[3].data else {
            panic!()
        };
        assert!(
            shipped
                .iter()
                .all(|&s| s >= start && s < start + 364 * 86_400)
        );
    }

    #[test]
    fn an_ordering_puts_the_low_column_at_or_below_the_high_one() {
        let plan = shop(10, 2_000);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let (Data::Moment(placed), Data::Moment(shipped)) = (
            &twin.tables[1].columns[2].data,
            &twin.tables[1].columns[3].data,
        ) else {
            panic!()
        };
        assert!(placed.iter().zip(shipped).all(|(a, b)| a <= b));
    }

    #[test]
    fn weekends_have_fewer_rows_than_weekdays() {
        let mut plan = shop(10, 50_000);
        plan.orders.clear();
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let Data::Moment(placed) = &twin.tables[1].columns[3].data else {
            panic!()
        };
        let mut by_weekday = [0u32; 7];
        for &s in placed {
            by_weekday[(s.div_euclid(86_400) + 3).rem_euclid(7) as usize] += 1;
        }
        assert!(
            by_weekday[6] < by_weekday[0] && by_weekday[5] < by_weekday[4],
            "{by_weekday:?}"
        );
    }

    #[test]
    fn a_nullable_column_has_about_its_share_of_nulls() {
        let plan = shop(10_000, 10);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let nulls = twin.tables[0].columns[2].nulls.as_ref().unwrap();
        let share = nulls.iter().map(|&n| f64::from(n)).sum::<f64>() / nulls.len() as f64;
        assert!((share - 0.1).abs() < 0.015, "{share}");
        assert!(twin.tables[0].columns[0].nulls.is_none());
    }

    #[test]
    fn a_conserved_total_is_the_sum_of_its_children() {
        let plan = Plan::from_json(
            r#"{"seed":2,"tables":[
              {"name":"o","rows":50,"columns":[
                {"name":"id","kind":"key"},
                {"name":"amount","kind":"measure","type":"decimal","scale":2,"mean":10}]},
              {"name":"p","rows":400,"columns":[
                {"name":"id","kind":"key"},
                {"name":"order_id","kind":"foreign_key","references":{"table":"o","column":"id"}},
                {"name":"paid","kind":"measure","type":"decimal","scale":2,"mean":5}]}],
              "conserves":[{"parent":["o","amount"],"child_key":["p","order_id"],"child_value":["p","paid"],"factor":1.0}]}"#,
        )
        .unwrap();
        assert!(
            plan.params().iter().all(|p| p.name != "shift[o.amount]"),
            "a conserved column has no shift"
        );
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let Data::Decimal { units: total, .. } = &twin.tables[0].columns[1].data else {
            panic!()
        };
        let Data::Decimal { units: paid, .. } = &twin.tables[1].columns[2].data else {
            panic!()
        };
        let Data::Ids { values: keys, .. } = &twin.tables[1].columns[1].data else {
            panic!()
        };
        let mut sums = vec![0i64; 50];
        for (k, p) in keys.iter().zip(paid) {
            sums[(*k - 1) as usize] += p;
        }
        assert_eq!(&sums, total);
    }

    #[test]
    fn a_parameter_that_is_not_positive_is_refused() {
        let plan = shop(10, 10);
        let mut theta = ones(&plan);
        theta[0] = 0.0;
        assert!(
            generate(&plan, &theta, 1.0)
                .unwrap_err()
                .contains("above 0")
        );
        assert!(
            generate(&plan, &theta[..1], 1.0)
                .unwrap_err()
                .contains("parameters")
        );
    }
}

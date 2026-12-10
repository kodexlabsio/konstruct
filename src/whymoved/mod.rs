//! `konstruct whymoved`: the exact decomposition of a metric's movement between two periods.
//!
//! The caller (Python, which runs the read-only queries) hands over the metric's formula and, per
//! cell, the sum of each of its factors in each period. Cells are the combinations of values of the
//! dimensions the lineage says reach the metric. This module splits the change of the formula's
//! value over the cells ([`arith`]), searches for the fewest segments that explain it
//! ([`search`]) and puts the path through the pipeline and the facts of the data on each
//! ([`assemble`]). Nothing here reads a file or a warehouse.

use std::collections::HashMap;

pub mod arith;
pub mod assemble;
pub mod search;

#[cfg(feature = "python")]
pub(crate) mod python;

use arith::{Decomposition, Formula, Totals, decompose};
use assemble::{Attribution, DimensionPath, Overall, Rows, SourceFact, attribute};
use search::{Dimension, Options};

/// One dimension as the caller measured it: a value per cell (`None` is a null).
pub struct RawDimension {
    pub name: String,
    pub values: Vec<Option<String>>,
}

/// Everything about the cells.
pub struct Cells {
    pub dimensions: Vec<RawDimension>,
    /// `a[i][c]`: factor `i`, cell `c`, first period; `b` the second.
    pub a: Vec<Vec<f64>>,
    pub b: Vec<Vec<f64>>,
    pub rows_a: Vec<f64>,
    pub rows_b: Vec<f64>,
    pub nulls_a: Vec<f64>,
    pub nulls_b: Vec<f64>,
    pub last_a: Vec<Option<String>>,
    pub last_b: Vec<Option<String>>,
    /// The first time in each cell in the first period, and its distinct times there.
    pub first_a: Vec<Option<String>>,
    pub days_a: Vec<f64>,
}

/// A segment with its numbers and its place in the pipeline.
#[derive(Debug)]
pub struct Segment {
    pub fixed: Vec<(String, Option<String>)>,
    pub contribution: f64,
    pub purity: f64,
    pub cells: usize,
    pub rows_a: f64,
    pub rows_b: f64,
    /// The sum of each factor in the segment, in each period.
    pub factor_a: Vec<f64>,
    pub factor_b: Vec<f64>,
    pub last_a: Option<String>,
    pub last_b: Option<String>,
    pub attribution: Attribution,
}

#[derive(Debug)]
pub struct Report {
    pub decomposition: Decomposition,
    pub segments: Vec<Segment>,
    /// The sum of the segments' contributions.
    pub explained: f64,
    /// The change less what the segments explain.
    pub residual: f64,
    /// The sum of the cells' absolute shares: how much moved, whichever way.
    pub gross: f64,
    /// The share of `gross` the segments carry, each counted by its absolute contribution.
    pub explained_share: f64,
    /// What the cells outside the segments moved up, and down: a residual that nets to little can
    /// hide both.
    pub residual_up: f64,
    pub residual_down: f64,
    pub scored: u64,
    pub cut_short: bool,
}

/// What the caller says about the pipeline.
pub struct Pipeline<'a> {
    pub metric: &'a str,
    pub paths: &'a [DimensionPath],
    pub facts: &'a [SourceFact],
    /// Whether the rows' own history (when they stopped, nulls that appeared) means anything: not
    /// when the two sides are two definitions over the same rows, or the rows read were cut short.
    pub row_facts: bool,
}

fn encode(raw: &RawDimension) -> Dimension {
    let mut index: HashMap<Option<&str>, u32> = HashMap::new();
    let mut dictionary: Vec<Option<String>> = Vec::new();
    let codes = raw
        .values
        .iter()
        .map(|v| {
            let key = v.as_deref();
            *index.entry(key).or_insert_with(|| {
                dictionary.push(v.clone());
                (dictionary.len() - 1) as u32
            })
        })
        .collect();
    Dimension {
        name: raw.name.clone(),
        codes,
        dictionary,
    }
}

/// Decompose, search and attribute.
pub fn analyse(
    formula: &Formula,
    cells: &Cells,
    pipeline: &Pipeline<'_>,
    options: &Options,
) -> Result<Report, arith::Error> {
    let n = cells.rows_a.len();
    let lengths_agree = cells.a.len() == formula.vars()
        && cells.b.len() == formula.vars()
        && cells.a.iter().chain(&cells.b).all(|c| c.len() == n)
        && cells.dimensions.iter().all(|d| d.values.len() == n)
        && [&cells.rows_b, &cells.nulls_a, &cells.nulls_b]
            .iter()
            .all(|c| c.len() == n)
        && cells.last_a.len() == n
        && cells.last_b.len() == n
        && cells.first_a.len() == n
        && cells.days_a.len() == n;
    if !lengths_agree {
        return Err(arith::Error(
            "the columns of the cells differ in length".into(),
        ));
    }
    let decomposition = decompose(
        formula,
        &Totals {
            a: &cells.a,
            b: &cells.b,
        },
    )?;
    let dimensions: Vec<Dimension> = cells.dimensions.iter().map(encode).collect();
    // What each cell's first factor was in the two periods; the search only breaks ties by it.
    let moves: Vec<(f64, f64)> = (0..n).map(|c| (cells.a[0][c], cells.b[0][c])).collect();
    let found = search::search(&dimensions, &decomposition.cells, &moves, options);
    let overall = Overall {
        last_a: cells.last_a.iter().flatten().max().cloned(),
        last_b: cells.last_b.iter().flatten().max().cloned(),
    };
    let mut segments = Vec::with_capacity(found.found.len());
    let mut explained = 0.0;
    let mut carried = 0.0;
    let mut taken = vec![false; n];
    for f in &found.found {
        let sum = |column: &[f64]| arith::ksum(f.cells.iter().map(|&c| column[c as usize]));
        let latest = |column: &[Option<String>]| {
            f.cells
                .iter()
                .filter_map(|&c| column[c as usize].as_ref())
                .max()
                .cloned()
        };
        let rows = Rows {
            rows_a: sum(&cells.rows_a),
            rows_b: sum(&cells.rows_b),
            nulls_a: sum(&cells.nulls_a),
            nulls_b: sum(&cells.nulls_b),
            first_a: f
                .cells
                .iter()
                .filter_map(|&c| cells.first_a[c as usize].as_ref())
                .min()
                .cloned(),
            days_a: f
                .cells
                .iter()
                .map(|&c| cells.days_a[c as usize])
                .fold(0.0, f64::max),
            last_a: latest(&cells.last_a),
            last_b: latest(&cells.last_b),
        };
        let values: Vec<(usize, Option<String>)> = f
            .fixed
            .iter()
            .map(|&(d, code)| (d, dimensions[d].dictionary[code as usize].clone()))
            .collect();
        let attribution = attribute(
            pipeline.metric,
            pipeline.paths,
            &values,
            &rows,
            &overall,
            pipeline.facts,
            pipeline.row_facts,
        );
        explained += f.contribution;
        carried += f.contribution.abs();
        for &c in &f.cells {
            taken[c as usize] = true;
        }
        segments.push(Segment {
            fixed: values
                .iter()
                .map(|(d, v)| (dimensions[*d].name.clone(), v.clone()))
                .collect(),
            contribution: f.contribution,
            purity: f.purity,
            cells: f.cells.len(),
            factor_a: cells.a.iter().map(|c| sum(c)).collect(),
            factor_b: cells.b.iter().map(|c| sum(c)).collect(),
            rows_a: rows.rows_a,
            rows_b: rows.rows_b,
            last_a: rows.last_a,
            last_b: rows.last_b,
            attribution,
        });
    }
    let gross = arith::ksum(decomposition.cells.iter().map(|s| s.abs()));
    let left = |up: bool| {
        arith::ksum(
            decomposition
                .cells
                .iter()
                .zip(&taken)
                .filter(|&(s, &t)| !t && (*s > 0.0) == up && *s != 0.0)
                .map(|(s, _)| *s),
        )
    };
    Ok(Report {
        residual: decomposition.change - explained,
        gross,
        explained_share: if gross > 0.0 { carried / gross } else { 0.0 },
        residual_up: left(true),
        residual_down: left(false),
        explained,
        decomposition,
        segments,
        scored: found.scored,
        cut_short: found.cut_short,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use arith::Tok;

    fn dim(name: &str, values: &[&str]) -> RawDimension {
        RawDimension {
            name: name.into(),
            values: values.iter().map(|v| Some((*v).to_string())).collect(),
        }
    }

    #[test]
    fn a_dropped_method_is_found_and_the_explained_and_residual_add_up() {
        // Revenue by payment method: gift_card fell from 8 to 2, card rose from 10 to 11.
        let cells = Cells {
            dimensions: vec![dim("method", &["card", "gift_card", "coupon"])],
            a: vec![vec![10.0, 8.0, 2.0]],
            b: vec![vec![11.0, 2.0, 2.0]],
            rows_a: vec![5.0, 4.0, 1.0],
            rows_b: vec![5.0, 1.0, 1.0],
            nulls_a: vec![0.0; 3],
            nulls_b: vec![0.0; 3],
            first_a: vec![Some("2026-01-01".into()); 3],
            days_a: vec![7.0; 3],
            last_a: vec![Some("2026-01-07".into()); 3],
            last_b: vec![
                Some("2026-01-14".into()),
                Some("2026-01-09".into()),
                Some("2026-01-14".into()),
            ],
        };
        let paths = [DimensionPath {
            name: "method".into(),
            source: "raw.payments".into(),
            column: "method".into(),
            loader: None,
            steps: vec![],
            filters: vec![],
        }];
        let formula = Formula::new(vec![Tok::Var(0)]).unwrap();
        let pipeline = Pipeline {
            metric: "revenue",
            paths: &paths,
            facts: &[],
            row_facts: true,
        };
        let report = analyse(&formula, &cells, &pipeline, &Options::default()).unwrap();
        assert_eq!(report.decomposition.change, -5.0);
        assert!((report.explained_share - 1.0).abs() < 1e-12);
        assert_eq!((report.residual_up, report.residual_down), (0.0, 0.0));
        assert_eq!(report.segments[0].fixed[0].1.as_deref(), Some("gift_card"));
        assert_eq!(report.segments[0].contribution, -6.0);
        assert!((report.explained + report.residual - report.decomposition.change).abs() < 1e-12);
        assert!(report.segments[0].attribution.facts[0].contains("stopped arriving"));
    }

    #[test]
    fn columns_of_different_lengths_are_refused() {
        let cells = Cells {
            dimensions: vec![dim("m", &["a"])],
            a: vec![vec![1.0, 2.0]],
            b: vec![vec![1.0, 2.0]],
            rows_a: vec![1.0],
            rows_b: vec![1.0],
            nulls_a: vec![0.0],
            nulls_b: vec![0.0],
            first_a: vec![None],
            days_a: vec![0.0],
            last_a: vec![None],
            last_b: vec![None],
        };
        let formula = Formula::new(vec![Tok::Var(0)]).unwrap();
        let pipeline = Pipeline {
            metric: "m",
            paths: &[],
            facts: &[],
            row_facts: true,
        };
        assert!(analyse(&formula, &cells, &pipeline, &Options::default()).is_err());
    }
}

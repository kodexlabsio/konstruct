//! Monetary unit sampling on the Merkle sum tree of a proof.
//!
//! A proof's tree weighs each leaf by the absolute value of its amount (its mass, in millionths),
//! so a point drawn in the total mass lands on a leaf with a chance proportional to its amount:
//! the selection of monetary unit sampling is the walk down the tree that `crate::proof` already
//! does. This module holds the arithmetic around it:
//!
//! - the confidence factor, the Poisson upper limit for a number of misstatements at a confidence,
//!   which the audit sampling tables round (3.00 for none at 95%);
//! - the sample size, `n = ceil(BV * CF / (TM - EM * EF))`, with the expansion factor of the
//!   tables for an expected misstatement;
//! - the seed, drawn from the commitment's root, so both sides reproduce the sample;
//! - the evaluation of what the sample found: each misstatement projected to the interval it
//!   stands for, and the upper misstatement limit at the confidence (the cell evaluation of the
//!   tables: basic precision, the projected misstatements and the incremental allowance).
//!
//! Every step is written out as text beside its numbers, so a reader follows the arithmetic.

use serde_json::{Value as Json, json};

use super::Error;
use crate::proof::tree::{Hash, digest, hex};

/// The most items a sample may hold, as a proof's request allows.
pub const MAX_SAMPLE: u64 = crate::proof::sample::MAX_SAMPLE;
/// The domain of the seed a sample is drawn from.
pub const SEED_DOMAIN: &[u8] = b"konstruct-assure-mus\0";
/// The most misstatements an evaluation ranks by their own confidence factor; each one beyond it
/// rises by the step of the last, which keeps the evaluation linear in the misstatements.
pub const MAX_RANKED: usize = 100;

/// The probability that a Poisson variable of mean `lambda` is at most `k`.
fn poisson_cdf(k: u64, lambda: f64) -> f64 {
    let mut term = (-lambda).exp();
    let mut total = term;
    for i in 1..=k {
        term *= lambda / i as f64;
        total += term;
    }
    total
}

/// The confidence factor for `k` misstatements at `confidence`: the mean `lambda` of a Poisson
/// variable for which `k` or fewer misstatements have probability `1 - confidence`. For none it is
/// `-ln(1 - confidence)`, which the tables round to 3.00 at 95% and 2.31 at 90%.
pub fn confidence_factor(k: u64, confidence: f64) -> Result<f64, Error> {
    if !(confidence > 0.0 && confidence < 1.0) {
        return Err(Error::new("a confidence is above 0 and below 1, as 0.95"));
    }
    let risk = 1.0 - confidence;
    if k == 0 {
        return Ok(-risk.ln());
    }
    let (mut low, mut high) = (0.0f64, 10.0 + 4.0 * k as f64);
    while poisson_cdf(k, high) > risk {
        high *= 2.0;
    }
    for _ in 0..100 {
        let middle = (low + high) / 2.0;
        if poisson_cdf(k, middle) > risk {
            low = middle;
        } else {
            high = middle;
        }
    }
    Ok((low + high) / 2.0)
}

/// The expansion factor of the audit sampling tables for an expected misstatement, by the risk of
/// incorrect acceptance (one less the confidence), interpolated between the risks the tables list.
pub fn expansion_factor(confidence: f64) -> Result<f64, Error> {
    const TABLE: [(f64, f64); 9] = [
        (0.01, 1.9),
        (0.05, 1.6),
        (0.10, 1.5),
        (0.15, 1.4),
        (0.20, 1.3),
        (0.25, 1.25),
        (0.30, 1.2),
        (0.37, 1.15),
        (0.50, 1.0),
    ];
    let risk = 1.0 - confidence;
    if !(TABLE[0].0..=TABLE[TABLE.len() - 1].0).contains(&(risk + 1e-12))
        && !(TABLE[0].0..=TABLE[TABLE.len() - 1].0).contains(&(risk - 1e-12))
    {
        return Err(Error::new(
            "with an expected misstatement, the confidence is from 0.50 to 0.99, where the tables \
             give an expansion factor",
        ));
    }
    for pair in TABLE.windows(2) {
        let ((r0, f0), (r1, f1)) = (pair[0], pair[1]);
        if risk <= r1 + 1e-12 {
            let at = ((risk - r0) / (r1 - r0)).clamp(0.0, 1.0);
            return Ok(f0 + (f1 - f0) * at);
        }
    }
    Ok(1.0)
}

/// Money as the arithmetic prints it: two decimals, grouped by thousands.
pub fn money(value: f64) -> String {
    let cents = (value.abs() * 100.0).round() as u128;
    let negative = value < 0.0 && cents > 0;
    let whole = (cents / 100).to_string();
    let mut grouped = String::new();
    for (i, digit) in whole.chars().enumerate() {
        if i > 0 && (whole.len() - i).is_multiple_of(3) {
            grouped.push(',');
        }
        grouped.push(digit);
    }
    format!(
        "{}{grouped}.{:02}",
        if negative { "-" } else { "" },
        cents % 100
    )
}

/// Money as a plain decimal with two places, as the files hold it.
pub fn plain(value: f64) -> String {
    // A sum of amounts that cancel can be a little below zero; it is written as zero, not -0.00.
    let rounded = (value * 100.0).round() / 100.0;
    format!("{:.2}", if rounded == 0.0 { 0.0 } else { rounded })
}

/// The plan of a sample: its size, its interval and the arithmetic that gives them.
pub fn plan(
    population: f64,
    materiality: f64,
    expected: f64,
    confidence: f64,
) -> Result<Json, Error> {
    if !(population.is_finite() && population > 0.0) {
        return Err(Error::new(
            "the population weighs nothing, so there is nothing to sample",
        ));
    }
    if !(materiality.is_finite() && materiality > 0.0) {
        return Err(Error::new("materiality is an amount above 0"));
    }
    if !(expected.is_finite() && expected >= 0.0) {
        return Err(Error::new(
            "the expected misstatement is an amount of 0 or more",
        ));
    }
    let factor = confidence_factor(0, confidence)?;
    let expansion = if expected > 0.0 {
        expansion_factor(confidence)?
    } else {
        1.0
    };
    let room = materiality - expected * expansion;
    if room <= 0.0 {
        return Err(Error::new(format!(
            "the expected misstatement times its expansion factor ({}) leaves no room within \
             materiality ({}): lower the expected misstatement",
            money(expected * expansion),
            money(materiality)
        )));
    }
    let exact = population * factor / room;
    let size = (exact.ceil() as u64).max(1);
    if size > MAX_SAMPLE {
        return Err(Error::new(format!(
            "the sample would be {size} items, above the {MAX_SAMPLE} a sample may hold: raise \
             materiality"
        )));
    }
    let interval = population / size as f64;
    let arithmetic = vec![
        format!(
            "confidence factor CF = -ln(1 - {confidence}) = {factor:.4} (the Poisson factor for no \
             misstatement)"
        ),
        if expected > 0.0 {
            format!(
                "expansion factor EF = {expansion:.2} (audit sampling tables, risk {:.2})",
                1.0 - confidence
            )
        } else {
            "expansion factor EF: none, as no misstatement is expected".to_string()
        },
        format!(
            "n = ceil(BV x CF / (TM - EM x EF)) = ceil({} x {factor:.4} / ({} - {} x {expansion:.2})) \
             = ceil({exact:.2}) = {size}",
            money(population),
            money(materiality),
            money(expected)
        ),
        format!(
            "sampling interval J = BV / n = {} / {size} = {}",
            money(population),
            money(interval)
        ),
    ];
    Ok(json!({
        "population": plain(population),
        "materiality": plain(materiality),
        "expected": plain(expected),
        "confidence": confidence,
        "factor": factor,
        "expansion": expansion,
        "size": size,
        "interval": plain(interval),
        "arithmetic": arithmetic,
    }))
}

/// The seed of a sample: BLAKE2b-256 of the domain, the commitment's root and the auditor's own
/// bytes (none, by default), so anyone holding the proof draws the same sample.
pub fn seed(root: &Hash, extra: &[u8]) -> Hash {
    digest(&[
        SEED_DOMAIN,
        root,
        &(extra.len() as u64).to_be_bytes(),
        extra,
    ])
}

/// The proof request that asks for the sample: `size` points of the total mass, at a fixed
/// interval from a start the seed draws.
pub fn request(proof: &str, size: u64, extra: &[u8]) -> Result<Json, Error> {
    let read = crate::proof::audit::read(proof)?;
    let drawn = seed(&read.root, extra);
    let mut request = crate::proof::audit::request(proof, 0, size, &drawn)?;
    request["selection"] = json!("systematic");
    Ok(request)
}

/// One item the sample found: its book value, the value the evidence supports and whether its
/// misstatement is already counted elsewhere (a misstatement a journal test found in full).
#[derive(Clone, Debug)]
pub struct Item {
    pub book: f64,
    pub audited: f64,
    pub known: bool,
}

/// What the sample shows: each misstatement projected to the interval it stands for, and the
/// upper misstatement limit at the confidence.
///
/// An item that weighs at least the interval is certain to be drawn, and its misstatement counts
/// as found, not projected. Any other item's misstatement is a fraction of its book value (its
/// tainting, at most 1), which stands for that fraction of the interval. The limit is the basic
/// precision `CF(0) x J`, plus each overstatement tainting times `J` times the rise in the
/// confidence factor its rank gives (`CF(i) - CF(i - 1)`, largest tainting first), plus the
/// misstatements of the items at or above the interval. Understatements are projected and
/// reported beside it, not netted against it.
pub fn evaluate(
    items: &[Item],
    population: f64,
    size: u64,
    confidence: f64,
) -> Result<Json, Error> {
    if size == 0 || population <= 0.0 {
        return Err(Error::new("a sample of no items has nothing to evaluate"));
    }
    let interval = population / size as f64;
    let mut found = 0.0f64;
    let mut over: Vec<f64> = Vec::new();
    let mut under: Vec<f64> = Vec::new();
    let mut counted = 0usize;
    for item in items {
        if item.known {
            counted += 1;
            continue;
        }
        let misstatement = item.book - item.audited;
        if misstatement.abs() < 0.005 {
            continue;
        }
        if item.book.abs() >= interval {
            found += misstatement.max(0.0);
            if misstatement < 0.0 {
                under.push(-misstatement / interval.max(item.book.abs()));
            }
            continue;
        }
        let tainting = if item.book == 0.0 {
            1.0
        } else {
            (misstatement / item.book.abs()).clamp(-1.0, 1.0)
        };
        if tainting > 0.0 {
            over.push(tainting);
        } else {
            under.push(-tainting);
        }
    }
    over.sort_by(|a, b| b.partial_cmp(a).unwrap_or(std::cmp::Ordering::Equal));
    let ranks = over.len().min(MAX_RANKED);
    let factors = (0..=ranks as u64)
        .map(|k| confidence_factor(k, confidence))
        .collect::<Result<Vec<f64>, Error>>()?;
    let base = factors[0];
    let basic = base * interval;
    let mut projected = found;
    let mut incremental = 0.0;
    let mut ranked = Vec::new();
    for (rank, tainting) in over.iter().enumerate() {
        let (factor, step) = if rank < MAX_RANKED {
            (factors[rank + 1], factors[rank + 1] - factors[rank])
        } else {
            let last = factors[ranks] - factors[ranks - 1];
            (factors[ranks] + last * (rank + 1 - ranks) as f64, last)
        };
        projected += tainting * interval;
        incremental += tainting * interval * (step - 1.0);
        ranked.push(json!({"tainting": tainting, "projected": plain(tainting * interval), "factor": factor}));
    }
    let upper = projected + basic + incremental;
    let understated: f64 = under.iter().map(|t| t * interval).sum();
    let mut arithmetic = vec![format!(
        "basic precision = CF(0) x J = {base:.4} x {} = {}",
        money(interval),
        money(basic)
    )];
    if found > 0.0 {
        arithmetic.push(format!(
            "misstatements of items at or above the interval, counted in full = {}",
            money(found)
        ));
    }
    for (rank, item) in ranked.iter().enumerate() {
        arithmetic.push(format!(
            "misstatement {}: tainting {:.4} x J = {}, ranked with factor {:.4}",
            rank + 1,
            item["tainting"].as_f64().unwrap_or(0.0),
            money(item["tainting"].as_f64().unwrap_or(0.0) * interval),
            item["factor"].as_f64().unwrap_or(0.0)
        ));
    }
    if !ranked.is_empty() {
        arithmetic.push(format!(
            "incremental allowance = sum of tainting x J x (CF(i) - CF(i-1) - 1) = {}",
            money(incremental)
        ));
    }
    arithmetic.push(format!(
        "upper misstatement limit = projected {} + basic precision {} + incremental allowance {} \
         = {}",
        money(projected),
        money(basic),
        money(incremental),
        money(upper)
    ));
    Ok(json!({
        "interval": plain(interval),
        "misstatements": over.len() + usize::from(found > 0.0),
        "counted_elsewhere": counted,
        "top_stratum": plain(found),
        "projected": plain(projected),
        "basic_precision": plain(basic),
        "incremental": plain(incremental),
        "upper_limit": plain(upper),
        "understatement": plain(understated),
        "ranked": ranked,
        "arithmetic": arithmetic,
    }))
}

/// The seed as the file shows it.
pub fn seed_hex(root: &Hash, extra: &[u8]) -> String {
    hex(&seed(root, extra))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn close(a: f64, b: f64, tolerance: f64) -> bool {
        (a - b).abs() <= tolerance
    }

    #[test]
    fn the_confidence_factors_are_the_poisson_ones_the_tables_round() {
        // The tables: 3.00, 4.75, 6.30 and 7.76 at 95%; 2.31, 3.89 at 90%; 4.61 at 99%.
        assert!(close(confidence_factor(0, 0.95).unwrap(), 2.9957, 1e-4));
        assert!(close(confidence_factor(1, 0.95).unwrap(), 4.7439, 1e-4));
        assert!(close(confidence_factor(2, 0.95).unwrap(), 6.2958, 1e-4));
        assert!(close(confidence_factor(3, 0.95).unwrap(), 7.7537, 1e-4));
        assert!(close(
            confidence_factor(0, 0.90).unwrap(),
            std::f64::consts::LN_10,
            1e-9
        ));
        assert!(close(confidence_factor(1, 0.90).unwrap(), 3.8897, 1e-4));
        assert!(close(confidence_factor(0, 0.99).unwrap(), 4.6052, 1e-4));
        assert!(confidence_factor(0, 1.0).is_err());
        assert!(confidence_factor(0, 0.0).is_err());
    }

    #[test]
    fn the_expansion_factors_are_the_tables() {
        assert!(close(expansion_factor(0.95).unwrap(), 1.6, 1e-9));
        assert!(close(expansion_factor(0.90).unwrap(), 1.5, 1e-9));
        assert!(close(expansion_factor(0.99).unwrap(), 1.9, 1e-9));
        assert!(close(expansion_factor(0.925).unwrap(), 1.55, 1e-9));
        assert!(expansion_factor(0.995).is_err());
    }

    #[test]
    fn the_sample_size_is_the_textbook_formula() {
        // BV 500,000, TM 25,000, EM 6,250 at 95%: 500,000 x 3.00 / (25,000 - 6,250 x 1.6) = 100.
        let planned = plan(500_000.0, 25_000.0, 6_250.0, 0.95).unwrap();
        assert_eq!(planned["size"], 100);
        assert_eq!(planned["interval"], "5000.00");
        // With nothing expected: ceil(5,000,000 x 2.9957 / 100,000) = 150.
        let planned = plan(5_000_000.0, 100_000.0, 0.0, 0.95).unwrap();
        assert_eq!(planned["size"], 150);
        assert!(
            planned["arithmetic"][2]
                .as_str()
                .unwrap()
                .ends_with("= 150")
        );
        assert!(plan(1_000.0, 10.0, 10.0, 0.95).is_err());
        assert!(plan(0.0, 10.0, 0.0, 0.95).is_err());
        assert!(plan(1e12, 1.0, 0.0, 0.95).is_err());
    }

    #[test]
    fn a_clean_sample_bounds_the_misstatement_by_its_basic_precision() {
        let found = evaluate(&[], 500_000.0, 100, 0.95).unwrap();
        assert_eq!(found["upper_limit"], plain(2.995_732_273_553_991 * 5_000.0));
        assert_eq!(found["misstatements"], 0);
    }

    #[test]
    fn misstatements_are_projected_and_ranked() {
        // J = 5,000. One item of 2,000 audited at 1,000 (tainting 0.5), one of 400 at 0 (1.0),
        // and one of 8,000 at 6,000 (at or above the interval: 2,000 counted in full).
        let items = [
            Item {
                book: 2_000.0,
                audited: 1_000.0,
                known: false,
            },
            Item {
                book: 400.0,
                audited: 0.0,
                known: false,
            },
            Item {
                book: 8_000.0,
                audited: 6_000.0,
                known: false,
            },
            Item {
                book: 900.0,
                audited: 900.0,
                known: false,
            },
            Item {
                book: 700.0,
                audited: 0.0,
                known: true,
            },
        ];
        let found = evaluate(&items, 500_000.0, 100, 0.95).unwrap();
        let (f0, f1, f2) = (
            confidence_factor(0, 0.95).unwrap(),
            confidence_factor(1, 0.95).unwrap(),
            confidence_factor(2, 0.95).unwrap(),
        );
        let projected = 2_000.0 + 1.0 * 5_000.0 + 0.5 * 5_000.0;
        let incremental = 5_000.0 * (f1 - f0 - 1.0) + 2_500.0 * (f2 - f1 - 1.0);
        let upper = projected + f0 * 5_000.0 + incremental;
        assert_eq!(found["projected"], plain(projected));
        assert_eq!(found["incremental"], plain(incremental));
        assert_eq!(found["upper_limit"], plain(upper));
        assert_eq!(found["counted_elsewhere"], 1);
        assert_eq!(found["misstatements"], 3);
    }

    #[test]
    fn money_is_grouped() {
        assert_eq!(money(1_234_567.891), "1,234,567.89");
        assert_eq!(money(-12.5), "-12.50");
        assert_eq!(money(0.0), "0.00");
        assert_eq!(money(-0.001), "0.00");
        assert_eq!(plain(-0.001), "0.00");
        assert_eq!(plain(-1e-12), "0.00");
        assert_eq!(plain(12.346), "12.35");
    }
}

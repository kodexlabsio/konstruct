//! A collateral schedule read into assets: each row's keys normalised, the rows whose keys cannot
//! be read reported with the reason, and a key that a schedule names twice kept on its first row
//! and reported, since the same asset listed twice in one book is a finding of its own.

use std::collections::{BTreeMap, HashMap};

use super::normalise::{AssetKind, KeyKind, key_text, normalise};
use crate::handshake::{Error, MAX_SET};

/// The most findings of each kind a check lists; the totals count them all.
pub const MAX_LISTED: usize = 1000;

/// The kind of every row, or of each.
#[derive(Debug, Clone)]
pub enum Kinds {
    /// No kind is given: every key is read on every row.
    Any,
    /// One kind for the whole schedule.
    One(AssetKind),
    /// A kind per row, as the schedule writes it.
    PerRow(Vec<String>),
}

/// The columns of a schedule, as text, by key: `fields[k][f][row]` is the `f`th field of key
/// `specs[k]` on a row.
#[derive(Debug, Clone)]
pub struct Schedule {
    pub specs: Vec<KeyKind>,
    pub fields: Vec<Vec<Vec<String>>>,
    pub kinds: Kinds,
    /// The amount advanced against each row's asset, in minor units.
    pub advanced: Option<Vec<i64>>,
    pub rows: usize,
}

/// One asset: a row with at least one key.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Asset {
    /// The row's number in the schedule, counting its first row of data as 1.
    pub row: u32,
    pub amount: u64,
    /// The text each key is hashed from, by the position of its kind in the specs.
    pub keys: Vec<Option<String>>,
}

/// A row's key that was refused, or used with a warning.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Finding {
    pub row: u32,
    /// The key the finding is about, or none for the row's kind.
    pub key: Option<KeyKind>,
    pub code: &'static str,
    pub reason: String,
}

/// A key a schedule names on more than one row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Duplicate {
    pub row: u32,
    /// The first row that names it, which keeps it.
    pub first: u32,
    pub key: KeyKind,
}

/// What a schedule holds, and what is wrong with it.
#[derive(Debug, Clone, Default)]
pub struct Checked {
    pub assets: Vec<Asset>,
    pub rows: u64,
    /// Rows left with no key to match on.
    pub keyless: u64,
    /// Keys read, by kind.
    pub keys: BTreeMap<&'static str, u64>,
    /// Rows, by the kind of asset (`unstated` when the schedule gives none).
    pub kinds: BTreeMap<&'static str, u64>,
    pub refused: Vec<Finding>,
    pub refused_total: u64,
    pub warnings: Vec<Finding>,
    pub warnings_total: u64,
    pub duplicates: Vec<Duplicate>,
    pub duplicates_total: u64,
    /// Findings by code, refused and warned together.
    pub problems: BTreeMap<&'static str, u64>,
    /// The total advanced against the assets, when the schedule gives amounts.
    pub advanced: Option<u64>,
}

/// Checks the shape of what the caller passed: one list per field of every key, each as long as
/// the schedule, and each kind named once.
fn check_shape(schedule: &Schedule) -> Result<(), Error> {
    if schedule.specs.is_empty() {
        return Err(Error::Input(
            "name at least one key (--key vin, for example)".into(),
        ));
    }
    if schedule.rows > MAX_SET {
        return Err(Error::TooLarge(format!(
            "{} rows; a schedule may hold at most {MAX_SET}",
            schedule.rows
        )));
    }
    let mut seen = Vec::new();
    for spec in &schedule.specs {
        if seen.contains(spec) {
            return Err(Error::Input(format!(
                "the key {} is named twice; name each kind of key once",
                spec.name()
            )));
        }
        seen.push(*spec);
    }
    if schedule.fields.len() != schedule.specs.len() {
        return Err(Error::Input(
            "there is not one set of columns per key".into(),
        ));
    }
    for (spec, columns) in schedule.specs.iter().zip(&schedule.fields) {
        if columns.len() != spec.fields().len() {
            return Err(Error::Input(format!(
                "the key {} takes {} columns ({}), and {} were given",
                spec.name(),
                spec.fields().len(),
                spec.fields().join(", "),
                columns.len()
            )));
        }
        if columns.iter().any(|c| c.len() != schedule.rows) {
            return Err(Error::Input(
                "a column is not as long as the schedule".into(),
            ));
        }
    }
    if let Kinds::PerRow(kinds) = &schedule.kinds
        && kinds.len() != schedule.rows
    {
        return Err(Error::Input(
            "the kind column is not as long as the schedule".into(),
        ));
    }
    if let Some(advanced) = &schedule.advanced
        && advanced.len() != schedule.rows
    {
        return Err(Error::Input("there is not one amount for each row".into()));
    }
    Ok(())
}

fn row_number(index: usize) -> u32 {
    u32::try_from(index + 1).unwrap_or(u32::MAX)
}

/// Reads a schedule into assets.
///
/// # Errors
///
/// [`Error::Input`] for columns that do not fit the keys, a negative amount or a key named twice,
/// and [`Error::TooLarge`] for more rows than a pledge exchanges.
pub fn check(schedule: &Schedule) -> Result<Checked, Error> {
    check_shape(schedule)?;
    let mut out = Checked {
        rows: schedule.rows as u64,
        ..Checked::default()
    };
    let mut first: HashMap<String, u32> = HashMap::with_capacity(schedule.rows);
    let mut advanced_total = 0u64;
    let note = |list: &mut Vec<Finding>, total: &mut u64, finding: Finding| {
        *total += 1;
        if list.len() < MAX_LISTED {
            list.push(finding);
        }
    };
    for index in 0..schedule.rows {
        let row = row_number(index);
        let kind = match &schedule.kinds {
            Kinds::Any => None,
            Kinds::One(kind) => Some(*kind),
            Kinds::PerRow(kinds) => match AssetKind::parse(&kinds[index]) {
                Some(kind) => Some(kind),
                None => {
                    *out.problems.entry("kind").or_default() += 1;
                    note(
                        &mut out.refused,
                        &mut out.refused_total,
                        Finding {
                            row,
                            key: None,
                            code: "kind",
                            reason: "the kind is not vehicle, invoice, equipment or other".into(),
                        },
                    );
                    out.keyless += 1;
                    continue;
                }
            },
        };
        *out.kinds
            .entry(kind.map_or("unstated", AssetKind::name))
            .or_default() += 1;
        let amount = match &schedule.advanced {
            Some(values) => u64::try_from(values[index]).map_err(|_| {
                Error::Input(format!(
                    "row {row} has a negative amount advanced; an advance is never negative"
                ))
            })?,
            None => 0,
        };
        let mut keys: Vec<Option<String>> = vec![None; schedule.specs.len()];
        for (position, spec) in schedule.specs.iter().enumerate() {
            if let (Some(asset), Some(row_kind)) = (spec.asset(), kind)
                && asset != row_kind
            {
                continue;
            }
            let fields: Vec<&str> = schedule.fields[position]
                .iter()
                .map(|column| column[index].as_str())
                .collect();
            // A key every field of which is blank is one the row does not give, as a schedule of
            // several keys leaves some rows without one; it is not a key that was refused.
            if fields.iter().all(|f| f.trim().is_empty()) {
                continue;
            }
            let normalised = match normalise(*spec, &fields) {
                Ok(n) => n,
                Err(problem) => {
                    *out.problems.entry(problem.code()).or_default() += 1;
                    note(
                        &mut out.refused,
                        &mut out.refused_total,
                        Finding {
                            row,
                            key: Some(*spec),
                            code: problem.code(),
                            reason: problem.to_string(),
                        },
                    );
                    continue;
                }
            };
            if let Some(warning) = normalised.warning {
                *out.problems.entry(warning.code()).or_default() += 1;
                note(
                    &mut out.warnings,
                    &mut out.warnings_total,
                    Finding {
                        row,
                        key: Some(*spec),
                        code: warning.code(),
                        reason: warning.to_string(),
                    },
                );
            }
            let text = key_text(*spec, &normalised.fields);
            if let Some(&earlier) = first.get(&text) {
                out.duplicates_total += 1;
                if out.duplicates.len() < MAX_LISTED {
                    out.duplicates.push(Duplicate {
                        row,
                        first: earlier,
                        key: *spec,
                    });
                }
                continue;
            }
            first.insert(text.clone(), row);
            *out.keys.entry(spec.name()).or_default() += 1;
            keys[position] = Some(text);
        }
        if keys.iter().all(Option::is_none) {
            out.keyless += 1;
            continue;
        }
        advanced_total = advanced_total.checked_add(amount).ok_or_else(|| {
            Error::Bound("the amounts advanced total more than a whole number can hold".into())
        })?;
        out.assets.push(Asset { row, amount, keys });
    }
    out.advanced = schedule.advanced.is_some().then_some(advanced_total);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pledge::normalise::check_digit;

    pub(crate) fn vin(serial: u32) -> String {
        let mut body = format!("1ZZAB12C0Z{serial:07}").into_bytes();
        body.truncate(17);
        body[8] = check_digit(&body) as u8;
        String::from_utf8(body).unwrap()
    }

    fn vins(values: &[&str]) -> Schedule {
        Schedule {
            specs: vec![KeyKind::Vin],
            fields: vec![vec![values.iter().map(|s| (*s).to_owned()).collect()]],
            kinds: Kinds::Any,
            advanced: Some((0..values.len() as i64).map(|i| 100 * (i + 1)).collect()),
            rows: values.len(),
        }
    }

    #[test]
    fn rows_become_assets_and_bad_keys_are_reported_by_row() {
        let good = vin(1);
        let schedule = vins(&[&good, "1ZZ12", "1ZZAB12C0ZOOOOOO1", ""]);
        let checked = check(&schedule).unwrap();
        assert_eq!(checked.assets.len(), 1);
        assert_eq!(checked.assets[0].row, 1);
        assert_eq!(checked.keyless, 3);
        assert_eq!(
            checked.refused_total, 2,
            "a blank key is absent, not refused"
        );
        let codes: Vec<_> = checked.refused.iter().map(|f| (f.row, f.code)).collect();
        assert_eq!(codes, [(2, "length"), (3, "forbidden_letter")]);
        assert_eq!(checked.advanced, Some(100));
    }

    #[test]
    fn an_empty_key_is_absent_not_refused() {
        // A schedule of two keys where some rows give only one: nothing is refused.
        let schedule = Schedule {
            specs: vec![KeyKind::Vin, KeyKind::Generic],
            fields: vec![
                vec![vec![vin(1), "".into(), "  ".into()]],
                vec![vec!["".into(), "tag-2".into(), "".into()]],
            ],
            kinds: Kinds::Any,
            advanced: None,
            rows: 3,
        };
        let checked = check(&schedule).unwrap();
        assert_eq!(checked.refused_total, 0, "{:?}", checked.refused);
        assert_eq!(checked.assets.len(), 2);
        assert_eq!(checked.keyless, 1);
        // A key of several fields with only some of them given is still refused.
        let partial = Schedule {
            specs: vec![KeyKind::Equipment],
            fields: vec![vec![vec!["Acme".into()], vec!["".into()]]],
            kinds: Kinds::Any,
            advanced: None,
            rows: 1,
        };
        assert_eq!(check(&partial).unwrap().refused_total, 1);
    }

    #[test]
    fn a_key_named_twice_stays_on_its_first_row_and_is_reported() {
        let a = vin(1);
        let b = vin(2);
        let checked = check(&vins(&[&a, &b, &a.to_lowercase()])).unwrap();
        assert_eq!(checked.assets.len(), 2);
        assert_eq!(
            checked.duplicates,
            [Duplicate {
                row: 3,
                first: 1,
                key: KeyKind::Vin
            }]
        );
        assert_eq!(checked.keyless, 1);
    }

    #[test]
    fn a_rows_kind_decides_which_keys_are_read() {
        let schedule = Schedule {
            specs: vec![KeyKind::Vin, KeyKind::Equipment, KeyKind::Generic],
            fields: vec![
                vec![vec![vin(1), vin(2), "".into()]],
                vec![
                    vec!["Acme".into(), "Acme".into(), "Acme".into()],
                    vec!["S1".into(), "S2".into(), "S3".into()],
                ],
                vec![vec!["t1".into(), "".into(), "t3".into()]],
            ],
            kinds: Kinds::PerRow(vec!["vehicle".into(), "Equipment".into(), "boat".into()]),
            advanced: None,
            rows: 3,
        };
        let checked = check(&schedule).unwrap();
        assert_eq!(checked.assets.len(), 2);
        // The vehicle reads its VIN and tag, not the equipment key; the equipment row the reverse.
        assert!(checked.assets[0].keys[0].is_some() && checked.assets[0].keys[1].is_none());
        assert!(checked.assets[1].keys[0].is_none() && checked.assets[1].keys[1].is_some());
        assert!(
            checked
                .refused
                .iter()
                .any(|f| f.row == 3 && f.code == "kind")
        );
        assert_eq!(checked.kinds.get("vehicle"), Some(&1));
        assert_eq!(checked.advanced, None);
    }

    #[test]
    fn columns_that_do_not_fit_and_negative_amounts_are_refused() {
        let mut schedule = vins(&["x"]);
        schedule.advanced = Some(vec![-1]);
        assert!(matches!(check(&schedule), Err(Error::Input(_))));
        let mut twice = vins(&["x"]);
        twice.specs.push(KeyKind::Vin);
        twice.fields.push(vec![vec!["x".into()]]);
        assert!(matches!(check(&twice), Err(Error::Input(m)) if m.contains("twice")));
        let mut short = vins(&["x", "y"]);
        short.fields[0][0].pop();
        assert!(check(&short).is_err());
    }
}

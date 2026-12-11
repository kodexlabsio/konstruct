//! Journal entry tests, computed over the lines of the journal and never judged.
//!
//! Each test is a rule a line meets or does not, over its own values and, for two of them, over the
//! population: a user's number of entries in the period, and the lines that share a key. Every
//! test is on by default and configurable, and the lines it flags are listed by their entry and
//! line, so the caller can open each from the commitment of the journal's proof and anyone can
//! check the rule on the row ([`recheck`]).
//!
//! | Test | A line is flagged when |
//! |---|---|
//! | `after_period_end` | it is dated in the period and posted after its end (and the grace days) |
//! | `weekend` | it was posted on a day the configuration names (Saturday and Sunday) |
//! | `rare_user` | its user posted fewer entries in the period than the configured number |
//! | `round_amount` | its amount is a multiple of the unit, and at least the minimum |
//! | `under_threshold` | its amount is just under an approval threshold, by the margin |
//! | `unsupported_revenue` | it is on a revenue account and its reference has no cash receipt or receivable |
//! | `duplicate` | another entry has a line with the same key (account, amount, date and reference) |
//!
//! A test is a `misstatement` test (by default `duplicate` and `unsupported_revenue`) or an
//! `exception` test; the lines a misstatement test flags on a revenue account are a known
//! misstatement of revenue, counted once however many tests flag them.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use serde_json::{Map, Value as Json, json};

use super::Error;
use super::mus::plain;

/// The tests, in the order a report lists them.
pub const TESTS: [&str; 7] = [
    "after_period_end",
    "weekend",
    "rare_user",
    "round_amount",
    "under_threshold",
    "unsupported_revenue",
    "duplicate",
];

fn title(test: &str) -> &'static str {
    match test {
        "after_period_end" => "Posted after the period end",
        "weekend" => "Posted at a weekend",
        "rare_user" => "Posted by a user who rarely posts",
        "round_amount" => "Round amount",
        "under_threshold" => "Just under an approval threshold",
        "unsupported_revenue" => "Revenue with no cash receipt or receivable",
        _ => "Duplicate entry",
    }
}

/// The configuration every test starts from; a user's configuration is merged over it.
pub fn defaults() -> Json {
    json!({
        "columns": {
            "entry": "entry_id", "line": "line_no", "account": "account", "amount": "amount",
            "date": "entry_date", "posted": "posted_at", "user": "user_id", "source": "source",
            "reference": "reference", "customer": "customer_id"
        },
        "revenue_accounts": ["revenue"],
        "support": [["raw.cash_receipts", "invoice_id"], ["raw.ar_ledger", "invoice_id"]],
        "after_period_end": {"enabled": true, "kind": "exception", "grace_days": 0},
        "weekend": {"enabled": true, "kind": "exception", "days": [6, 7]},
        "rare_user": {"enabled": true, "kind": "exception", "max_entries": 3},
        "round_amount": {"enabled": true, "kind": "exception", "unit": 1000, "minimum": 10000},
        "under_threshold": {"enabled": true, "kind": "exception",
                            "thresholds": [10000, 25000, 100000], "margin": 0.05},
        "unsupported_revenue": {"enabled": true, "kind": "misstatement"},
        "duplicate": {"enabled": true, "kind": "misstatement",
                      "keys": ["account", "amount", "date", "reference"]}
    })
}

/// Each setting of `config` that is not the standard one, as its path (`columns.account`,
/// `duplicate.keys`), the test it belongs to if any, its value and the standard value (null for a
/// setting the standard has not). Whether a test is on and its kind are left to the caller, which
/// reports them as such, and so is the period end, which is the audit's.
pub fn departures(config: &Json) -> Vec<(String, Option<&'static str>, Json, Json)> {
    fn walk(
        path: &str,
        test: Option<&'static str>,
        given: &Json,
        standard: &Json,
        out: &mut Vec<(String, Option<&'static str>, Json, Json)>,
    ) {
        match (given, standard) {
            (Json::Object(given), Json::Object(standard)) => {
                let keys: BTreeSet<&String> = given.keys().chain(standard.keys()).collect();
                for key in keys {
                    if test.is_some() && path.is_empty() && (key == "enabled" || key == "kind") {
                        continue;
                    }
                    let below = if path.is_empty() {
                        key.clone()
                    } else {
                        format!("{path}.{key}")
                    };
                    walk(
                        &below,
                        test,
                        given.get(key).unwrap_or(&Json::Null),
                        standard.get(key).unwrap_or(&Json::Null),
                        out,
                    );
                }
            }
            _ if given == standard => {}
            _ => out.push((path.to_string(), test, given.clone(), standard.clone())),
        }
    }
    let standard = defaults();
    let mut out = Vec::new();
    let empty = Map::new();
    let given = config.as_object().unwrap_or(&empty);
    let keys: BTreeSet<&String> = given
        .keys()
        .chain(standard.as_object().into_iter().flatten().map(|(k, _)| k))
        .collect();
    for key in keys {
        if key == "period_end" {
            continue;
        }
        let test = TESTS.iter().copied().find(|t| t == key);
        let (path, given_value, standard_value) = (
            if test.is_some() {
                String::new()
            } else {
                key.clone()
            },
            given.get(key).unwrap_or(&Json::Null),
            &standard[key.as_str()],
        );
        walk(&path, test, given_value, standard_value, &mut out);
    }
    out
}

fn merge(base: &mut Json, over: &Json) {
    match (base, over) {
        (Json::Object(base), Json::Object(over)) => {
            for (key, value) in over {
                merge(base.entry(key.clone()).or_insert(Json::Null), value);
            }
        }
        (base, over) => *base = over.clone(),
    }
}

/// The configuration of a run: the defaults with `given` merged over them, refused where a value
/// is of the wrong kind.
pub fn config(given: Option<&Json>, period_end: &str) -> Result<Json, Error> {
    let mut merged = defaults();
    if let Some(given) = given {
        if !given.is_object() {
            return Err(Error::new("the journal tests' configuration is an object"));
        }
        merge(&mut merged, given);
    }
    if days(period_end).is_none() {
        return Err(Error::new(format!(
            "the period end '{period_end}' is not a date, as 2026-12-31"
        )));
    }
    merged["period_end"] = json!(period_end);
    for test in TESTS {
        let kind = merged[test]["kind"].as_str().unwrap_or("");
        if kind != "misstatement" && kind != "exception" {
            return Err(Error::new(format!(
                "the kind of the test {test} is misstatement or exception"
            )));
        }
    }
    if merged["round_amount"]["unit"]
        .as_f64()
        .is_none_or(|u| u <= 0.0)
    {
        return Err(Error::new("a round amount's unit is a number above 0"));
    }
    Ok(merged)
}

/// A cell as text: a string, a number, or the text of a tagged value (a date, a decimal).
pub fn text(cell: &Json) -> Option<String> {
    match cell {
        Json::Null => None,
        Json::String(s) => Some(s.clone()),
        Json::Number(n) => Some(n.to_string()),
        Json::Bool(b) => Some(b.to_string()),
        Json::Object(map) => map.get("v").and_then(Json::as_str).map(str::to_string),
        Json::Array(_) => None,
    }
}

/// A cell as a number; None for one that is not finite, so `NaN` and `inf` count as nothing.
pub fn number(cell: &Json) -> Option<f64> {
    text(cell)
        .and_then(|t| t.trim().parse::<f64>().ok())
        .filter(|n| n.is_finite())
}

/// Days since 1970-01-01 of a date or timestamp written as `YYYY-MM-DD...`.
pub fn days(text: &str) -> Option<i64> {
    let bytes = text.as_bytes();
    if bytes.len() < 10 || bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let year: i64 = text.get(0..4)?.parse().ok()?;
    let month: i64 = text.get(5..7)?.parse().ok()?;
    let day: i64 = text.get(8..10)?.parse().ok()?;
    if !(1..=12).contains(&month) || !(1..=31).contains(&day) {
        return None;
    }
    // Howard Hinnant's days_from_civil.
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (month + 9) % 12;
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Some(era * 146_097 + doe - 719_468)
}

/// The ISO weekday (1 is Monday, 7 is Sunday) of a day since 1970-01-01, a Thursday.
pub fn weekday(days: i64) -> i64 {
    (days + 3).rem_euclid(7) + 1
}

const DAY_NAMES: [&str; 7] = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
];

struct Columns {
    entry: String,
    line: String,
    account: String,
    amount: String,
    date: String,
    posted: String,
    user: String,
    reference: String,
}

impl Columns {
    fn of(config: &Json) -> Columns {
        let name = |key: &str| config["columns"][key].as_str().unwrap_or(key).to_string();
        Columns {
            entry: name("entry"),
            line: name("line"),
            account: name("account"),
            amount: name("amount"),
            date: name("date"),
            posted: name("posted"),
            user: name("user"),
            reference: name("reference"),
        }
    }
}

fn cell<'a>(row: &'a Json, column: &str) -> &'a Json {
    row.get(column).unwrap_or(&Json::Null)
}

fn revenue_accounts(config: &Json) -> HashSet<String> {
    config["revenue_accounts"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Json::as_str)
        .map(str::to_lowercase)
        .collect()
}

/// Whether a line, on its own values, meets the rule of `test`; the reason when it does. The rules
/// that need the population (`rare_user`, `unsupported_revenue`, `duplicate`) are checked here
/// only on what the line itself shows; [`run`] adds what the population shows.
fn row_rule(test: &str, row: &Json, config: &Json, c: &Columns) -> Option<String> {
    let period_end = days(config["period_end"].as_str().unwrap_or(""))?;
    let amount = number(cell(row, &c.amount));
    match test {
        "after_period_end" => {
            let dated = days(&text(cell(row, &c.date))?)?;
            let posted_text = text(cell(row, &c.posted))?;
            let posted = days(&posted_text)?;
            let grace = config[test]["grace_days"].as_i64().unwrap_or(0);
            (dated <= period_end && posted > period_end + grace).then(|| {
                format!(
                    "dated {} and posted {}, after the period end {}",
                    text(cell(row, &c.date)).unwrap_or_default(),
                    &posted_text[..10],
                    config["period_end"].as_str().unwrap_or("")
                )
            })
        }
        "weekend" => {
            let posted_text = text(cell(row, &c.posted))?;
            let day = weekday(days(&posted_text)?);
            let listed = config[test]["days"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Json::as_i64)
                .any(|d| d == day);
            listed.then(|| {
                format!(
                    "posted on {}, a {}",
                    &posted_text[..10],
                    DAY_NAMES[(day - 1) as usize]
                )
            })
        }
        "round_amount" => {
            let amount = amount?;
            let unit = config[test]["unit"].as_f64().unwrap_or(1000.0);
            let minimum = config[test]["minimum"].as_f64().unwrap_or(0.0);
            let cents = (amount.abs() * 100.0).round() as i128;
            let unit_cents = (unit * 100.0).round() as i128;
            (amount.abs() >= minimum && unit_cents > 0 && cents % unit_cents == 0)
                .then(|| format!("{} is a multiple of {}", plain(amount), plain(unit)))
        }
        "under_threshold" => {
            let amount = amount?.abs();
            let margin = config[test]["margin"].as_f64().unwrap_or(0.05);
            config[test]["thresholds"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Json::as_f64)
                .find(|t| amount < *t && amount >= t * (1.0 - margin))
                .map(|t| {
                    format!(
                        "{} is within {:.0}% under the approval threshold {}",
                        plain(amount),
                        margin * 100.0,
                        plain(t)
                    )
                })
        }
        "unsupported_revenue" => {
            let account = text(cell(row, &c.account))?.to_lowercase();
            revenue_accounts(config)
                .contains(&account)
                .then(|| format!("a line on the revenue account {account}"))
        }
        "rare_user" => text(cell(row, &c.user)).map(|u| format!("posted by {u}")),
        "duplicate" => Some(String::new()),
        _ => None,
    }
}

fn key_of(row: &Json, keys: &[String], c: &Columns) -> String {
    keys.iter()
        .map(|k| {
            let column = match k.as_str() {
                "account" => &c.account,
                "amount" => &c.amount,
                "date" => &c.date,
                "reference" => &c.reference,
                "user" => &c.user,
                other => other,
            };
            let value = cell(row, column);
            match number(value) {
                Some(n) if k == "amount" => plain(n),
                _ => text(value).unwrap_or_default(),
            }
        })
        .collect::<Vec<_>>()
        .join("\u{1f}")
}

fn duplicate_keys(config: &Json) -> Vec<String> {
    config["duplicate"]["keys"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Json::as_str)
        .map(str::to_string)
        .collect()
}

/// The tests over `rows` (each line as an object of column to value), with `support` the
/// references that have a cash receipt or a receivable, or None when they could not be read
/// (and `unsupported_revenue` is then not run).
pub fn run(rows: &[Json], config: &Json, support: Option<&HashSet<String>>) -> Json {
    let c = Columns::of(config);
    let revenue = revenue_accounts(config);
    // A user's entries in the period: one pass.
    let mut entries_by_user: HashMap<String, HashSet<String>> = HashMap::new();
    let mut entries: HashSet<String> = HashSet::new();
    // A flag names its line by entry and line number, so two lines that share both cannot be told
    // apart by whoever checks the flag.
    let mut named: HashSet<(String, String)> = HashSet::new();
    let mut ambiguous: BTreeSet<(String, String)> = BTreeSet::new();
    for row in rows {
        let entry = text(cell(row, &c.entry)).unwrap_or_default();
        let line = text(cell(row, &c.line)).unwrap_or_default();
        if !named.insert((entry.clone(), line.clone())) {
            ambiguous.insert((entry.clone(), line));
        }
        entries.insert(entry.clone());
        if let Some(user) = text(cell(row, &c.user)) {
            entries_by_user.entry(user).or_default().insert(entry);
        }
    }
    let max_entries = config["rare_user"]["max_entries"].as_u64().unwrap_or(3) as usize;
    // The first entry with each key: one pass, in the order of the entries' ids.
    let keys = duplicate_keys(config);
    let mut first: HashMap<String, String> = HashMap::new();
    let mut order: Vec<usize> = (0..rows.len()).collect();
    order.sort_by_cached_key(|i| {
        let row = &rows[*i];
        (
            text(cell(row, &c.entry)).unwrap_or_default(),
            text(cell(row, &c.line)).unwrap_or_default(),
        )
    });
    let mut duplicate_of: HashMap<usize, String> = HashMap::new();
    for i in order {
        let row = &rows[i];
        let entry = text(cell(row, &c.entry)).unwrap_or_default();
        let key = key_of(row, &keys, &c);
        match first.get(&key) {
            Some(earlier) if *earlier != entry => {
                duplicate_of.insert(i, earlier.clone());
            }
            Some(_) => {}
            None => {
                first.insert(key, entry);
            }
        }
    }
    let mut known: BTreeMap<(String, String), f64> = BTreeMap::new();
    let mut tests = Vec::new();
    for test in TESTS {
        let settings = &config[test];
        let enabled = settings["enabled"].as_bool().unwrap_or(true);
        let kind = settings["kind"].as_str().unwrap_or("exception");
        let mut note = None;
        if test == "unsupported_revenue" && support.is_none() {
            note = Some(
                "not run: the references of cash receipts and receivables could not be read"
                    .to_string(),
            );
        }
        let mut flagged = Vec::new();
        let mut amount = 0.0f64;
        if enabled && note.is_none() {
            for (i, row) in rows.iter().enumerate() {
                let Some(mut detail) = row_rule(test, row, config, &c) else {
                    continue;
                };
                let mut extra = Map::new();
                match test {
                    "rare_user" => {
                        let user = text(cell(row, &c.user)).unwrap_or_default();
                        let count = entries_by_user.get(&user).map_or(0, HashSet::len);
                        if count >= max_entries {
                            continue;
                        }
                        detail = format!(
                            "posted by {user}, who posted {count} entries in the period (fewer than {max_entries})"
                        );
                        extra.insert("entries_by_user".into(), json!(count));
                    }
                    "unsupported_revenue" => {
                        let reference = text(cell(row, &c.reference)).unwrap_or_default();
                        if !reference.is_empty() && support.is_some_and(|s| s.contains(&reference))
                        {
                            continue;
                        }
                        detail = if reference.is_empty() {
                            format!("{detail} with no reference to an invoice")
                        } else {
                            format!(
                                "{detail}: its reference {reference} has no cash receipt or receivable"
                            )
                        };
                    }
                    "duplicate" => {
                        let Some(earlier) = duplicate_of.get(&i) else {
                            continue;
                        };
                        detail =
                            format!("the same {} as a line of entry {earlier}", keys.join(", "));
                        extra.insert("duplicate_of".into(), json!(earlier));
                    }
                    _ => {}
                }
                let entry = text(cell(row, &c.entry)).unwrap_or_default();
                let line = text(cell(row, &c.line)).unwrap_or_default();
                let value = number(cell(row, &c.amount)).unwrap_or(0.0);
                let on_revenue = text(cell(row, &c.account))
                    .is_some_and(|a| revenue.contains(&a.to_lowercase()));
                if on_revenue {
                    amount += value;
                    if kind == "misstatement" {
                        known.insert((entry.clone(), line.clone()), value);
                    }
                }
                let mut item = json!({
                    "entry": entry, "line": line, "amount": plain(value),
                    "account": text(cell(row, &c.account)), "detail": detail,
                });
                if let Some(map) = item.as_object_mut() {
                    map.extend(extra);
                }
                flagged.push(item);
            }
        }
        tests.push(json!({
            "name": test, "title": title(test), "kind": kind, "enabled": enabled,
            "count": flagged.len(), "revenue_amount": plain(amount),
            "flagged": flagged, "note": note,
        }));
    }
    let total: f64 = known.values().sum();
    json!({
        "period_end": config["period_end"],
        "lines": rows.len(),
        "entries": entries.len(),
        "users": entries_by_user.len(),
        "tests": tests,
        "known_misstatement": plain(total),
        "known_lines": known.keys().map(|(e, l)| json!([e, l])).collect::<Vec<_>>(),
        "ambiguous": ambiguous.iter().take(10).map(|(e, l)| json!([e, l])).collect::<Vec<_>>(),
    })
}

/// Checks a flag on the row it names, as an opening of the journal's commitment shows it: the
/// rule on the row's own values. What only the population shows (a user's number of entries, the
/// references with support) is the stated value, which this cannot see.
pub fn recheck(test: &str, item: &Json, row: &Json, config: &Json) -> Result<(), String> {
    if !TESTS.contains(&test) {
        return Err(format!("no journal test is named {test}"));
    }
    let c = Columns::of(config);
    let entry = text(cell(row, &c.entry)).unwrap_or_default();
    let line = text(cell(row, &c.line)).unwrap_or_default();
    if item["entry"].as_str() != Some(entry.as_str())
        || item["line"].as_str() != Some(line.as_str())
    {
        return Err("the opened row is another entry or line than the flag names".into());
    }
    let amount = number(cell(row, &c.amount)).map(plain);
    if amount.as_deref() != item["amount"].as_str() {
        return Err(format!(
            "the opened row's amount is {}, not the {} the flag states",
            amount.unwrap_or_default(),
            item["amount"].as_str().unwrap_or("")
        ));
    }
    if row_rule(test, row, config, &c).is_none() {
        return Err(format!("the opened row does not meet the rule of {test}"));
    }
    if test == "unsupported_revenue"
        && let Some(reference) = text(cell(row, &c.reference))
        && !reference.is_empty()
        && !item["detail"].as_str().unwrap_or("").contains(&reference)
    {
        return Err("the flag names another reference than the opened row".into());
    }
    Ok(())
}

/// Checks a duplicate flag: both rows opened, from different entries, with the same key.
pub fn recheck_pair(row: &Json, earlier: &Json, config: &Json) -> Result<(), String> {
    let c = Columns::of(config);
    let keys = duplicate_keys(config);
    if text(cell(row, &c.entry)) == text(cell(earlier, &c.entry)) {
        return Err("the duplicate and its original are the same entry".into());
    }
    if key_of(row, &keys, &c) != key_of(earlier, &keys, &c) {
        return Err("the duplicate and its original differ in their key".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(
        entry: &str,
        account: &str,
        amount: &str,
        date: &str,
        posted: &str,
        user: &str,
        reference: Option<&str>,
    ) -> Json {
        json!({"entry_id": entry, "line_no": 1, "account": account, "amount": {"t": "dec", "v": amount},
               "entry_date": {"t": "date", "v": date}, "posted_at": {"t": "timestamp", "v": posted},
               "user_id": user, "source": "manual", "reference": reference})
    }

    fn fixture() -> Vec<Json> {
        let mut rows = Vec::new();
        for i in 0..20 {
            rows.push(line(
                &format!("E{i:03}"),
                "revenue",
                &format!("{}.37", 1000 + i * 13),
                "2026-06-02",
                "2026-06-02 10:00:00",
                "system",
                Some(&format!("INV{i}")),
            ));
        }
        rows.push(line(
            "E900",
            "revenue",
            "24900.00",
            "2026-12-31",
            "2027-01-04 09:00:00",
            "system",
            None,
        ));
        rows.push(line(
            "E901",
            "revenue",
            "50000.00",
            "2026-11-14",
            "2026-11-14 11:00:00",
            "j.doe",
            None,
        ));
        rows.push(line(
            "E902",
            "revenue",
            "1013.37",
            "2026-06-02",
            "2026-06-03 10:00:00",
            "system",
            Some("INV1"),
        ));
        rows
    }

    fn found(report: &Json, test: &str) -> Vec<String> {
        report["tests"]
            .as_array()
            .unwrap()
            .iter()
            .find(|t| t["name"] == test)
            .unwrap()["flagged"]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f["entry"].as_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn each_test_flags_its_lines() {
        let config = config(None, "2026-12-31").unwrap();
        let support: HashSet<String> = (0..20).map(|i| format!("INV{i}")).collect();
        let report = run(&fixture(), &config, Some(&support));
        assert_eq!(found(&report, "after_period_end"), ["E900"]);
        assert_eq!(found(&report, "weekend"), ["E901"]); // 2026-11-14 is a Saturday
        assert_eq!(found(&report, "rare_user"), ["E901"]);
        assert_eq!(found(&report, "round_amount"), ["E901"]);
        assert_eq!(found(&report, "under_threshold"), ["E900"]);
        assert_eq!(found(&report, "unsupported_revenue"), ["E900", "E901"]);
        assert_eq!(found(&report, "duplicate"), ["E902"]);
        // Known: the two unsupported lines and the duplicate, once each.
        assert_eq!(report["known_misstatement"], "75913.37");
        // Without the support, the test is not run and says so.
        let report = run(&fixture(), &config, None);
        assert!(found(&report, "unsupported_revenue").is_empty());
    }

    #[test]
    fn a_flag_is_rechecked_on_its_row_and_a_changed_row_fails() {
        let config = config(None, "2026-12-31").unwrap();
        let rows = fixture();
        let report = run(&rows, &config, Some(&HashSet::new()));
        let tests = report["tests"].as_array().unwrap();
        let late = &tests[0]["flagged"][0];
        assert!(recheck("after_period_end", late, &rows[20], &config).is_ok());
        let mut changed = rows[20].clone();
        changed["posted_at"] = json!({"t": "timestamp", "v": "2026-12-30 09:00:00"});
        assert!(recheck("after_period_end", late, &changed, &config).is_err());
        changed = rows[20].clone();
        changed["amount"] = json!({"t": "dec", "v": "24900.01"});
        assert!(recheck("after_period_end", late, &changed, &config).is_err());
        assert!(recheck_pair(&rows[22], &rows[1], &config).is_ok());
        assert!(recheck_pair(&rows[22], &rows[2], &config).is_err());
    }

    #[test]
    fn every_setting_that_is_not_the_standard_one_is_named_by_its_path() {
        let standard = config(None, "2026-12-31").unwrap();
        assert!(departures(&standard).is_empty());
        let given = json!({"columns": {"account": "gl"}, "duplicate": {"keys": ["entry_id"],
            "kind": "exception"}, "rare_user": {"enabled": false}, "extra": 1});
        let changed = departures(&config(Some(&given), "2026-12-31").unwrap());
        let paths: Vec<(&str, Option<&str>)> = changed
            .iter()
            .map(|(p, t, _, _)| (p.as_str(), *t))
            .collect();
        assert_eq!(
            paths,
            [
                ("columns.account", None),
                ("keys", Some("duplicate")),
                ("extra", None)
            ]
        );
    }

    #[test]
    fn an_unknown_test_and_a_number_that_is_not_finite_are_refused() {
        let config = config(None, "2026-12-31").unwrap();
        let rows = fixture();
        let flag = json!({"entry": rows[0]["entry_id"], "line": "1",
                          "amount": text(&rows[0]["amount"]).unwrap()});
        assert_eq!(
            recheck("bogus", &flag, &rows[0], &config),
            Err("no journal test is named bogus".to_string())
        );
        for written in ["NaN", "inf", "-inf", "1e999"] {
            assert_eq!(
                number(&json!({"t": "dec", "v": written})),
                None,
                "{written}"
            );
        }
        assert_eq!(number(&json!("12.5")), Some(12.5));
    }

    #[test]
    fn lines_that_share_an_entry_and_line_number_are_reported() {
        let config = config(None, "2026-12-31").unwrap();
        let mut rows = fixture();
        assert!(
            run(&rows, &config, None)["ambiguous"]
                .as_array()
                .unwrap()
                .is_empty()
        );
        rows.push(rows[0].clone());
        let report = run(&rows, &config, None);
        assert_eq!(report["ambiguous"], json!([[rows[0]["entry_id"], "1"]]));
    }

    #[test]
    fn dates_and_weekdays() {
        assert_eq!(days("1970-01-01"), Some(0));
        assert_eq!(weekday(days("2026-11-14").unwrap()), 6);
        assert_eq!(weekday(days("2026-12-31").unwrap()), 4);
        assert_eq!(days("2026-13-01"), None);
        assert!(config(None, "soon").is_err());
        assert!(config(Some(&json!({"duplicate": {"kind": "bad"}})), "2026-12-31").is_err());
    }
}

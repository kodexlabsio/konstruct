//! The measures of a TMDL file (Power BI) and the filter arguments of their `CALCULATE`s.
//!
//! A measure is `measure Name = expression`, the expression on the same line, on the lines after
//! it, or between three backticks. The expression is cut into tokens only far enough to match
//! parentheses and to skip strings, quoted table names, `[column]` names and comments; a
//! `CALCULATE(expression, filter, ...)` gives a site for each filter argument, whose span is the
//! argument without the space around it. Nothing is evaluated.

use super::{Site, SiteKind, sql};

/// One measure: its name and the span of its expression.
struct Measure {
    name: String,
    start: usize,
    end: usize,
}

fn indent(line: &str) -> usize {
    line.len() - line.trim_start().len()
}

/// The name that starts `rest` (`'My name'` or `Name`) and what follows it.
fn name_of(rest: &str) -> Option<(String, &str)> {
    if let Some(quoted) = rest.strip_prefix('\'') {
        let mut name = String::new();
        let mut chars = quoted.char_indices().peekable();
        while let Some((at, c)) = chars.next() {
            if c == '\'' {
                if chars.peek().is_some_and(|&(_, n)| n == '\'') {
                    name.push('\'');
                    chars.next();
                    continue;
                }
                return Some((name, &quoted[at + 1..]));
            }
            name.push(c);
        }
        return None;
    }
    let end = rest
        .find(|c: char| c.is_whitespace() || c == '=')
        .unwrap_or(rest.len());
    (end > 0).then(|| (rest[..end].to_string(), &rest[end..]))
}

/// Whether a line of a TMDL object is one of its properties (`formatString: 0`), which ends an
/// expression that continues on lines.
fn is_property(trimmed: &str) -> bool {
    let word_end = trimmed
        .find(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .unwrap_or(trimmed.len());
    word_end > 0 && trimmed[word_end..].starts_with(':')
        || ["annotation ", "extendedProperty ", "changedProperty "]
            .iter()
            .any(|k| trimmed.starts_with(k))
}

fn measures(text: &str) -> Vec<Measure> {
    let mut found = Vec::new();
    let mut lines: Vec<(usize, &str)> = Vec::new();
    let mut at = 0;
    for line in text.split_inclusive('\n') {
        lines.push((at, line.trim_end_matches(['\n', '\r'])));
        at += line.len();
    }
    let mut i = 0;
    while i < lines.len() {
        let (base, line) = lines[i];
        let trimmed = line.trim_start();
        let Some(rest) = trimmed.strip_prefix("measure ") else {
            i += 1;
            continue;
        };
        let Some((name, after)) = name_of(rest.trim_start()) else {
            i += 1;
            continue;
        };
        let Some(after) = after.trim_start().strip_prefix('=') else {
            i += 1;
            continue;
        };
        let head = after.trim_start();
        let first = base + line.len() - head.len();
        let level = indent(line);
        if let Some(fenced) = head.strip_prefix("```") {
            // A fenced expression runs to the closing fence.
            let body_from = first + 3 + (fenced.len() - fenced.trim_start().len());
            let close = text[first + 3..].find("```").map(|p| first + 3 + p);
            if let Some(close) = close {
                let body = &text[body_from.min(close)..close];
                found.push(Measure {
                    name,
                    start: body_from.min(close),
                    end: body_from.min(close) + body.trim_end().len(),
                });
                i = lines.partition_point(|&(s, _)| s <= close);
                continue;
            }
            i += 1;
            continue;
        }
        let mut start = first;
        let mut end = first + head.trim_end().len();
        let mut j = i + 1;
        if head.is_empty() {
            // The expression starts on a later line.
            start = usize::MAX;
            end = 0;
        }
        while j < lines.len() {
            let (lbase, l) = lines[j];
            let t = l.trim();
            if t.is_empty() {
                j += 1;
                continue;
            }
            if indent(l) <= level || is_property(t) {
                break;
            }
            if start == usize::MAX {
                start = lbase + indent(l);
            }
            end = lbase + l.trim_end().len();
            j += 1;
        }
        if start != usize::MAX && end > start {
            found.push(Measure { name, start, end });
        }
        i = j.max(i + 1);
    }
    found
}

/// The offsets that end each argument of the call whose `(` is at `open`, and the offset of its
/// `)`: the top-level commas, then the parenthesis.
fn arguments(text: &str, open: usize) -> Option<Vec<usize>> {
    let bytes = text.as_bytes();
    let mut depth = 0usize;
    let mut cuts = Vec::new();
    let mut i = open;
    while i < bytes.len() {
        match bytes[i] {
            b'"' | b'\'' => {
                let quote = bytes[i];
                i += 1;
                while i < bytes.len() {
                    if bytes[i] == quote {
                        if bytes.get(i + 1) == Some(&quote) {
                            i += 2;
                            continue;
                        }
                        break;
                    }
                    i += 1;
                }
            }
            b'[' => {
                while i < bytes.len() && bytes[i] != b']' {
                    i += 1;
                }
            }
            b'/' if bytes.get(i + 1) == Some(&b'/') => {
                while i < bytes.len() && bytes[i] != b'\n' {
                    i += 1;
                }
                continue;
            }
            b'(' => depth += 1,
            b')' => {
                depth -= 1;
                if depth == 0 {
                    cuts.push(i);
                    return Some(cuts);
                }
            }
            b',' if depth == 1 => cuts.push(i),
            _ => {}
        }
        i += 1;
    }
    None
}

/// The sites of a TMDL `text`: each measure as an item (its alias is its name in lower case, its
/// text the DAX), and each filter argument of each `CALCULATE` in it as a condition. The scope of
/// each is the measure's name.
pub fn sites(text: &str) -> Vec<Site> {
    let starts = sql::line_starts(text);
    let mut out = Vec::new();
    let mut calls = 0;
    // Nested calls repeat their text in each site that holds it: past this the file is reported.
    let budget = 16 * text.len() + 65536;
    let spent = std::cell::Cell::new(0usize);
    for measure in measures(text) {
        let body = &text[measure.start..measure.end];
        let site = |kind: SiteKind, clause, from: usize, to: usize, select, alias| {
            let held = if spent.get() > budget {
                String::new()
            } else {
                text[from..to].to_string()
            };
            spent.set(spent.get() + held.len());
            Site {
                kind,
                clause,
                group: 0,
                select,
                joined: false,
                from_jinja: false,
                binders: Vec::new(),
                start: from,
                end: to,
                line: sql::line_at(&starts, from),
                text: held,
                jinja: false,
                alias,
                scope: Some(measure.name.clone()),
            }
        };
        out.push(site(
            SiteKind::Item,
            "measure",
            measure.start,
            measure.end,
            0,
            Some(measure.name.to_ascii_lowercase()),
        ));
        let upper = body.to_ascii_uppercase();
        let mut attempts = 0;
        let mut from = 0;
        while let Some(p) = upper[from..].find("CALCULATE") {
            let at = from + p;
            from = at + "CALCULATE".len();
            let before_ok = at == 0 || !body.as_bytes()[at - 1].is_ascii_alphanumeric();
            let open = body[from..].trim_start();
            if !before_ok || !open.starts_with('(') {
                continue;
            }
            let open_at = from + body[from..].len() - open.len();
            attempts += 1;
            if attempts > 64 {
                // Each call is matched to its closing parenthesis by a scan to the end of the
                // measure, closed or not: this many in one measure is not a measure.
                return vec![sql::too_deep(text.len())];
            }
            let Some(cuts) = arguments(body, open_at) else {
                continue;
            };
            calls += 1;
            let mut begin = open_at + 1;
            for (n, &cut) in cuts.iter().enumerate() {
                let arg = &body[begin..cut];
                let lead = arg.len() - arg.trim_start().len();
                let (a, b) = (begin + lead, begin + lead + arg.trim().len());
                if b > a {
                    // The first argument is what is aggregated, the others are conditions.
                    let (kind, clause) = if n == 0 {
                        (SiteKind::Item, "aggregate")
                    } else {
                        (SiteKind::Conjunct, "calculate")
                    };
                    out.push(site(
                        kind,
                        clause,
                        measure.start + a,
                        measure.start + b,
                        calls,
                        None,
                    ));
                }
                begin = cut + 1;
            }
        }
    }
    if spent.get() > budget {
        return vec![sql::too_deep(text.len())];
    }
    out.sort_by_key(|s| (s.start, s.end));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const TABLE: &str = "table Orders\n\tmeasure 'Active customers' = CALCULATE(DISTINCTCOUNT(Orders[customer_id]), Orders[order_date] >= TODAY() - 90, Orders[status] = \"paid\")\n\t\tformatString: 0\n\n\tmeasure Spread =\n\t\t\tCALCULATE(\n\t\t\t\tSUM(Orders[amount]),\n\t\t\t\tOrders[region] = \"a,b)\"\n\t\t\t)\n\t\tlineageTag: x\n\n\tcolumn c\n";

    fn cut(found: &[Site]) -> Vec<(String, String, usize)> {
        found
            .iter()
            .map(|s| (s.scope.clone().unwrap(), s.text.clone(), s.line))
            .collect()
    }

    #[test]
    fn each_filter_argument_of_a_calculate_is_a_site_of_its_measure() {
        let found = sites(TABLE);
        let conjuncts: Vec<_> = cut(&found
            .iter()
            .filter(|s| s.kind == SiteKind::Conjunct)
            .cloned()
            .collect::<Vec<_>>());
        assert_eq!(
            conjuncts,
            [
                (
                    "Active customers".to_string(),
                    "Orders[order_date] >= TODAY() - 90".to_string(),
                    2
                ),
                (
                    "Active customers".to_string(),
                    "Orders[status] = \"paid\"".to_string(),
                    2
                ),
                (
                    "Spread".to_string(),
                    "Orders[region] = \"a,b)\"".to_string(),
                    8
                ),
            ]
        );
        for site in &found {
            assert_eq!(site.text, TABLE[site.start..site.end]);
        }
    }

    #[test]
    fn a_measure_is_an_item_that_ends_before_its_properties() {
        let items: Vec<_> = sites(TABLE)
            .into_iter()
            .filter(|s| s.kind == SiteKind::Item && s.clause == "measure")
            .collect();
        assert_eq!(items.len(), 2);
        assert!(items[0].text.ends_with("\"paid\")"));
        assert!(items[1].text.starts_with("CALCULATE(") && items[1].text.ends_with(')'));
        assert_eq!(items[1].alias.as_deref(), Some("spread"));
    }

    #[test]
    fn a_fenced_expression_is_read_between_its_fences() {
        let text = "\tmeasure M = ```\n\t\t\tCALCULATE(SUM(T[a]), T[b] = 1)\n\t\t\t```\n\t\tformatString: 0\n";
        let found = sites(text);
        let filters: Vec<_> = found
            .iter()
            .filter(|s| s.kind == SiteKind::Conjunct)
            .map(|s| s.text.as_str())
            .collect();
        assert_eq!(filters, ["T[b] = 1"]);
    }

    #[test]
    fn calls_that_are_never_closed_are_reported_in_linear_time() {
        // A ratio of two sizes, so a slow build or an emulated machine does not fail it: four times
        // the calls take about four times as long, where a quadratic read takes sixteen.
        let read = |n: usize| {
            let text = format!("table T\n\tmeasure M = {}1\n", "CALCULATE(".repeat(n));
            (0..3)
                .map(|_| {
                    let started = std::time::Instant::now();
                    let found = sites(&text);
                    assert!(found.iter().any(|s| s.kind == SiteKind::Unsafe));
                    started.elapsed()
                })
                .min()
                .unwrap()
                .as_secs_f64()
        };
        let (small, large) = (read(15_000), read(60_000));
        assert!(large < small * 10.0, "{small} s, then {large} s");
    }
}

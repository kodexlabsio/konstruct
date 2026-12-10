//! The `sql:` of each field of a LookML file, and the sites in it.
//!
//! LookML is blocks of `key: value` pairs: a view holds fields (`measure: name { ... }`), and a
//! field's `sql:` runs to `;;`. The file is cut into those blocks without evaluating anything;
//! the sites inside a `sql:` are those of [`sql`], with the field as their scope, `view.field`.
//! A measure's `filters: [field: "value"]` gives one site for each value, a condition that the
//! field equals it (the span is the value between its quotes, and `alias` is the field).

use super::{Site, sql};

fn scope_of(blocks: &[(String, String)]) -> Option<String> {
    let owner = blocks.iter().rev().find(|(kind, _)| {
        matches!(
            kind.as_str(),
            "measure" | "dimension" | "dimension_group" | "filter"
        )
    });
    let view = blocks.iter().find(|(kind, _)| kind == "view");
    match (view, owner) {
        (Some((_, v)), Some((_, f))) => Some(format!("{v}.{f}")),
        _ => None,
    }
}

/// The `field: "value"` pairs of the list that starts at `open` (a `[`), with the byte span of
/// each value between its quotes, and the offset after the list. A list that is not only such
/// pairs gives none, and is reported as it is by the caller not finding them.
fn filter_pairs(text: &str, open: usize) -> (Vec<(String, usize, usize)>, usize) {
    let bytes = text.as_bytes();
    let mut i = open + 1;
    let mut pairs = Vec::new();
    let mut clean = true;
    while i < bytes.len() && bytes[i] != b']' {
        if bytes[i].is_ascii_whitespace() || bytes[i] == b',' {
            i += 1;
            continue;
        }
        let start = i;
        while i < bytes.len()
            && (bytes[i].is_ascii_alphanumeric() || matches!(bytes[i], b'_' | b'.'))
        {
            i += 1;
        }
        let name = &text[start..i];
        while bytes.get(i).is_some_and(u8::is_ascii_whitespace) {
            i += 1;
        }
        if name.is_empty() || bytes.get(i) != Some(&b':') {
            clean = false;
            // Whole characters: the next byte may be the middle of one.
            i += text[i..].chars().next().map_or(1, char::len_utf8);
            continue;
        }
        i += 1;
        while bytes.get(i).is_some_and(u8::is_ascii_whitespace) {
            i += 1;
        }
        if bytes.get(i) != Some(&b'"') {
            // An unquoted value (`field: status`) is not the pair form read here.
            clean = false;
            while i < bytes.len() && bytes[i] != b',' && bytes[i] != b']' {
                i += 1;
            }
            continue;
        }
        let from = i + 1;
        let to = text[from..].find('"').map_or(bytes.len(), |p| from + p);
        pairs.push((name.to_string(), from, to));
        i = to + 1;
    }
    if !clean {
        pairs.clear();
    }
    (pairs, i + 1)
}

/// The sites in the `sql:` of the fields of LookML `text`.
pub fn sites(text: &str) -> Vec<Site> {
    let bytes = text.as_bytes();
    let mut found = Vec::new();
    let starts = sql::line_starts(text);
    let budget = sql::Budget::of(text.len());
    let mut selects = 0;
    // The blocks entered: the word before the colon and the name after it.
    let mut blocks: Vec<(String, String)> = Vec::new();
    let mut pending: Option<(String, String)> = None;
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'#' => {
                i += bytes[i..]
                    .iter()
                    .position(|&c| c == b'\n')
                    .unwrap_or(bytes.len() - i);
            }
            b'"' => {
                i += 1;
                while i < bytes.len() && bytes[i] != b'"' {
                    i += if bytes[i] == b'\\' { 2 } else { 1 };
                }
                i += 1;
            }
            b'{' if i > 0 && bytes[i - 1] == b'$' => {
                // A reference, `${TABLE}`, is not a block.
                i += bytes[i..]
                    .iter()
                    .position(|&c| c == b'}')
                    .map_or(bytes.len() - i, |p| p + 1);
            }
            b'{' => {
                blocks.push(pending.take().unwrap_or_default());
                i += 1;
            }
            b'}' => {
                blocks.pop();
                i += 1;
            }
            c if c.is_ascii_alphabetic() || c == b'_' => {
                let start = i;
                while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                    i += 1;
                }
                let word = &text[start..i];
                if bytes.get(i) != Some(&b':') {
                    continue;
                }
                i += 1;
                if word == "sql" {
                    let end = text[i..].find(";;").map_or(bytes.len(), |p| i + p);
                    let lead = text[i..end].len() - text[i..end].trim_start().len();
                    let begin = i + lead;
                    let content_end = begin + text[begin..end].trim_end().len();
                    let scope = scope_of(&blocks);
                    let lines = sql::line_at(&starts, begin) - 1;
                    let inside = sql::sites_within(&text[begin..content_end], &budget);
                    let used = inside.iter().map(|s| s.select + 1).max().unwrap_or(0);
                    for mut site in inside {
                        site.scope = scope.clone();
                        found.push(site.shifted(begin, lines, selects));
                    }
                    selects += used;
                    i = end;
                } else if word == "filters" && text[i..].trim_start().starts_with('[') {
                    let open = i + text[i..].len() - text[i..].trim_start().len();
                    let (pairs, after) = filter_pairs(text, open);
                    let scope = scope_of(&blocks);
                    for (field, from, to) in pairs {
                        found.push(Site {
                            kind: super::SiteKind::Conjunct,
                            clause: "filter",
                            group: 0,
                            select: 0,
                            joined: false,
                            from_jinja: false,
                            binders: Vec::new(),
                            start: from,
                            end: to,
                            line: sql::line_at(&starts, from),
                            text: text[from..to].to_string(),
                            jinja: false,
                            alias: Some(field.to_ascii_lowercase()),
                            scope: scope.clone(),
                        });
                    }
                    i = after.min(bytes.len());
                } else {
                    let rest = text[i..].trim_start_matches([' ', '\t']);
                    let name: String = rest
                        .chars()
                        .take_while(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '+')
                        .collect();
                    pending = Some((word.to_string(), name));
                }
            }
            _ => i += 1,
        }
    }
    if budget.exceeded() {
        return vec![sql::too_deep(text.len())];
    }
    found
}

#[cfg(test)]
mod tests {
    use super::*;

    const VIEW: &str = "view: orders {\n  sql_table_name: raw.orders ;;\n\n  measure: active {\n    type: count_distinct\n    sql: CASE WHEN ${TABLE}.d >= current_date - 90 THEN ${TABLE}.c END ;;\n  }\n}\n";

    #[test]
    fn a_measure_sql_gives_its_conditions_with_view_and_field_as_scope() {
        let found = sites(VIEW);
        assert_eq!(found.len(), 1);
        assert_eq!(
            &VIEW[found[0].start..found[0].end],
            "${TABLE}.d >= current_date - 90"
        );
        assert_eq!(found[0].scope.as_deref(), Some("orders.active"));
        assert_eq!(found[0].line, 6);
    }

    #[test]
    fn a_comment_and_a_string_do_not_open_blocks() {
        let text = "view: v {\n  # measure: no {\n  measure: m { description: \"a { b\" sql: case when x > 1 then y end ;; }\n}\n";
        let found = sites(text);
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].scope.as_deref(), Some("v.m"));
    }

    #[test]
    fn a_filters_list_gives_each_value_as_a_site_of_its_field() {
        let text = "view: v {\n  measure: m {\n    type: count\n    filters: [status: \"complete\", v.region: \"EU\"]\n  }\n}\n";
        let found = sites(text);
        let seen: Vec<_> = found
            .iter()
            .map(|s| (s.alias.clone().unwrap(), &text[s.start..s.end], s.line))
            .collect();
        assert_eq!(
            seen,
            [
                ("status".to_string(), "complete", 4),
                ("v.region".to_string(), "EU", 4)
            ]
        );
        assert_eq!(found[0].scope.as_deref(), Some("v.m"));
        let other = "view: v {\n measure: m {\n filters: [field: status, value: \"x\"]\n }\n}\n";
        assert!(sites(other).is_empty());
    }

    #[test]
    fn the_budget_is_the_files_not_each_blocks() {
        let block = format!(
            "  dimension: d {{ sql: {}1 as x{} ;; }}\n",
            "(select ".repeat(30),
            ") as x".repeat(30)
        );
        let text = format!("view: v {{\n{}}}\n", block.repeat(4000));
        let found = sites(&text);
        let held: usize = found.iter().map(|s| s.text.len()).sum();
        assert!(held <= 16 * text.len() + 65536, "{held}");
    }
}

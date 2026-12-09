//! A business glossary, read as definitions: the terms of JSON Lines, YAML and CSV files, and the
//! graph of which term is built from which.
//!
//! Each entry has a name, a description, a definition or a formula, and optionally synonyms, an
//! acronym (a synonym) and `uses`, the names of the terms it is built from. Reading never
//! executes or fetches anything, and what a hostile file can cost is bounded: the size of a file,
//! the entries, the length of a line, a name or a text, the items of a list, the problems
//! reported, and the bytes copied out of the files altogether (a YAML alias can stand for a large
//! value many times, so the copies are counted, not the values).
//!
//! A term that has the name of one in `definitions.yml` (or a synonym of one) is left out and
//! reported, since `definitions.yml` is the project's own word. Names are one term when they
//! make the same node id (`Net revenue` and `Net-revenue`). A `uses` that names no term, a term
//! that uses itself and a cycle of `uses` are problems, never errors. What a term is built from,
//! directly or not, is worked out when asked ([`uses::reach`]), never stored.

pub mod format;
pub mod uses;

#[cfg(feature = "python")]
pub mod python;

use std::collections::{HashMap, HashSet};

/// The largest file read, in bytes.
pub const MAX_BYTES: usize = 50_000_000;
/// The most entries a file gives, the longest line (in bytes), and the most items a list field
/// keeps.
pub const MAX_ENTRIES: usize = 100_000;
pub const MAX_LINE: usize = 1 << 20;
pub const MAX_LIST: usize = 200;
/// The longest name (and list item), in characters, and the longest text of a definition.
pub const MAX_NAME: usize = 200;
pub const MAX_TEXT: usize = 20_000;
/// The problems reported before the rest are only counted, and how many characters of a name a
/// problem shows.
const MAX_PROBLEMS: usize = 500;
const SHOWN: usize = 60;

/// The extensions a glossary file has, and the format each says: what discovery looks for.
pub const EXTENSIONS: [(&str, &str); 6] = [
    ("jsonl", "jsonl"),
    ("ndjson", "jsonl"),
    ("yml", "yaml"),
    ("yaml", "yaml"),
    ("csv", "csv"),
    ("tsv", "csv"),
];

/// The problems found, `path:line: message`, capped, and the budget of bytes copied out of the
/// files: twice what was read, and a megabyte.
pub struct Problems {
    list: Vec<String>,
    more: usize,
    left: usize,
    spent: bool,
}

impl Problems {
    pub fn new(input: usize) -> Self {
        Self {
            list: Vec::new(),
            more: 0,
            left: input.saturating_mul(2).saturating_add(1 << 20),
            spent: false,
        }
    }

    pub fn add(&mut self, problem: String) {
        if self.list.len() < MAX_PROBLEMS {
            self.list.push(problem);
        } else {
            self.more += 1;
        }
    }

    /// `text` cut to at most `limit` characters, and counted against the budget. Once the budget
    /// is gone every text is empty and [`Problems::spent`] is true.
    pub fn take(&mut self, text: &str, limit: usize) -> String {
        let text = match text.char_indices().nth(limit) {
            Some((at, _)) => &text[..at],
            None => text,
        };
        if text.len() > self.left {
            self.left = 0;
            self.spent = true;
            return String::new();
        }
        self.left -= text.len();
        text.to_owned()
    }

    /// Whether the budget of bytes is gone.
    pub fn spent(&self) -> bool {
        self.spent
    }

    fn finish(mut self) -> Vec<String> {
        if self.more > 0 {
            let more = self.more;
            self.list
                .push(format!("{more} more problems are not shown"));
        }
        self.list
    }
}

/// A name as a problem shows it, cut when long.
fn short(name: &str) -> String {
    let mut chars = name.chars();
    let text: String = chars.by_ref().take(SHOWN).collect();
    if chars.next().is_some() {
        format!("{text}...")
    } else {
        text
    }
}

/// A name as a problem shows it: quoted, and cut when long.
pub fn show(name: &str) -> String {
    let mut chars = name.chars();
    let text: String = chars.by_ref().take(SHOWN).collect();
    if chars.next().is_some() {
        format!("{text:?}...")
    } else {
        format!("{text:?}")
    }
}

/// The node id suffix of a name, as `konstruct.semantics.definitions.slug` makes it: runs of
/// anything but a lower-case letter or digit are one `_`, none at the ends.
pub fn slug(name: &str) -> String {
    let mut out = String::new();
    let mut gap = false;
    for c in name.to_lowercase().chars() {
        if c.is_ascii_lowercase() || c.is_ascii_digit() {
            if gap && !out.is_empty() {
                out.push('_');
            }
            gap = false;
            out.push(c);
        } else {
            gap = true;
        }
    }
    if out.is_empty() {
        "term".to_owned()
    } else {
        out
    }
}

/// A field as a file gives it.
pub enum Value {
    Null,
    Text(String),
    List(Vec<String>),
    /// A kind of value the field cannot hold.
    Bad(&'static str),
}

/// One entry as read, before it meets the others.
pub struct Raw {
    pub name: String,
    pub text: String,
    pub synonyms: Vec<String>,
    pub uses: Vec<String>,
    pub path: String,
    pub line: usize,
}

/// Whether a character would move a terminal's cursor or reorder its text: a control character
/// (the line break and the tab apart, in a description), a bidirectional override or a line or
/// paragraph separator.
fn blocked(c: char) -> bool {
    c.is_control()
        || matches!(
            c,
            '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}' | '\u{2028}' | '\u{2029}'
        )
}

/// A text without such characters (but the line break and the tab) and with its ends trimmed.
fn clean(text: &str) -> String {
    text.chars()
        .map(|c| {
            if blocked(c) && c != '\n' && c != '\t' {
                ' '
            } else {
                c
            }
        })
        .collect::<String>()
        .trim()
        .to_owned()
}

/// A name or a label on one line.
fn one_line(text: &str) -> String {
    text.chars()
        .map(|c| if blocked(c) { ' ' } else { c })
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn cut(text: String, limit: usize) -> String {
    match text.char_indices().nth(limit) {
        Some((at, _)) => text[..at].trim_end().to_owned(),
        None => text,
    }
}

/// The entry that a file's fields make, or `None` (with the reason in `problems`) when it has no
/// name or says nothing about the term.
pub fn entry(
    path: &str,
    line: usize,
    fields: Vec<(String, Value)>,
    problems: &mut Problems,
) -> Option<Raw> {
    let mut name: Option<String> = None;
    let (mut description, mut definition, mut formula) = (None, None, None);
    let (mut synonyms, mut uses) = (Vec::new(), Vec::new());
    let mut seen: HashSet<String> = HashSet::new();
    for (key, value) in fields {
        let key = key.trim().to_lowercase();
        let slot = match key.as_str() {
            "name" | "term" => 0,
            "description" => 1,
            "definition" => 2,
            "formula" => 3,
            "synonyms" | "synonym" | "aliases" | "acronym" | "acronyms" => 4,
            "uses" => 5,
            _ => continue,
        };
        // A field given twice keeps its first value, as a repeated column of a CSV does.
        if slot != 4 && !seen.insert(key.clone()) {
            continue;
        }
        let list = match value {
            Value::Null => continue,
            Value::Bad(kind) => {
                problems.add(format!("{path}:{line}: `{key}` is {kind}, not text"));
                continue;
            }
            Value::Text(text) if slot >= 4 => vec![text],
            Value::Text(text) => {
                match slot {
                    0 => name = Some(one_line(&text)),
                    1 => description = Some(clean(&text)),
                    2 => definition = Some(clean(&text)),
                    _ => formula = Some(clean(&text)),
                }
                continue;
            }
            Value::List(list) if slot >= 4 => list,
            Value::List(_) => {
                problems.add(format!("{path}:{line}: `{key}` is a list, not text"));
                continue;
            }
        };
        if list.len() > MAX_LIST {
            problems.add(format!(
                "{path}:{line}: `{key}` has more than {MAX_LIST} items; the rest are not read"
            ));
        }
        let items = list
            .into_iter()
            .take(MAX_LIST)
            .map(|item| cut(one_line(&item), MAX_NAME))
            .filter(|item| !item.is_empty());
        if slot == 4 {
            synonyms.extend(items);
        } else {
            uses.extend(items);
        }
    }
    let name = name.unwrap_or_default();
    if name.is_empty() {
        problems.add(format!("{path}:{line}: an entry has no `name`; skipped"));
        return None;
    }
    if name.chars().count() > MAX_NAME {
        problems.add(format!(
            "{path}:{line}: a name longer than {MAX_NAME} characters; skipped"
        ));
        return None;
    }
    let formula = formula
        .filter(|f| !f.is_empty())
        .map(|f| format!("Formula: {f}"));
    let pieces: Vec<String> = [description, definition, formula]
        .into_iter()
        .flatten()
        .filter(|piece| !piece.is_empty())
        .collect();
    if pieces.is_empty() {
        problems.add(format!(
            "{path}:{line}: term {} has no description, definition or formula; skipped",
            show(&name)
        ));
        return None;
    }
    let text = cut(pieces.join(" "), MAX_TEXT);
    Some(Raw {
        name,
        text,
        synonyms,
        uses,
        path: path.to_owned(),
        line,
    })
}

/// A term that already exists, from `definitions.yml`: its name, synonyms and where it is.
pub struct Existing {
    pub name: String,
    pub synonyms: Vec<String>,
    pub location: String,
}

/// A glossary term, ready to become a definition.
#[derive(Debug, PartialEq, Eq)]
pub struct Term {
    pub name: String,
    pub text: String,
    pub path: String,
    pub line: usize,
    pub synonyms: Vec<String>,
    /// The terms it is built from, by name, each a glossary term or one of `definitions.yml`.
    pub uses: Vec<String>,
}

pub struct Glossary {
    pub terms: Vec<Term>,
    pub problems: Vec<String>,
    /// For each file, the entries it gave and the terms that were kept.
    pub counts: Vec<(usize, usize)>,
}

/// What a name means: a glossary term (by position) or an existing one.
#[derive(Clone, Copy)]
enum Owner {
    Glossary(usize),
    Existing(usize),
}

/// Reads the files, given as (path, bytes), against the `existing` terms.
pub fn read(files: &[(String, Vec<u8>)], existing: &[Existing]) -> Glossary {
    let total: usize = files
        .iter()
        .map(|(_, bytes)| bytes.len().min(MAX_BYTES))
        .sum();
    let mut problems = Problems::new(total);
    let mut raws: Vec<(usize, Raw)> = Vec::new();
    let mut counts = vec![(0usize, 0usize); files.len()];
    for (index, (path, bytes)) in files.iter().enumerate() {
        let Some(format) = format::format_of(path) else {
            problems.add(format!(
                "{path}: not a glossary file (use .jsonl, .ndjson, .yml, .yaml, .csv or .tsv)"
            ));
            continue;
        };
        if bytes.len() > MAX_BYTES {
            problems.add(format!(
                "{path}: larger than {} MB, so it is not read",
                MAX_BYTES / 1_000_000
            ));
            continue;
        }
        let found = format::read(path, format, bytes, &mut problems);
        counts[index].0 = found.len();
        raws.extend(found.into_iter().map(|raw| (index, raw)));
    }
    // Names and synonyms by lower case, and names by node id: two names with one id are one term.
    let mut owners: HashMap<String, Owner> = HashMap::new();
    let mut slugs: HashMap<String, Owner> = HashMap::new();
    for (i, term) in existing.iter().enumerate() {
        for name in std::iter::once(&term.name).chain(&term.synonyms) {
            owners
                .entry(name.to_lowercase())
                .or_insert(Owner::Existing(i));
        }
        slugs.entry(slug(&term.name)).or_insert(Owner::Existing(i));
    }
    let mut kept: Vec<(usize, Raw)> = Vec::new();
    for (file, mut raw) in raws {
        let key = raw.name.to_lowercase();
        let id = slug(&raw.name);
        match owners.get(&key).or_else(|| slugs.get(&id)) {
            Some(Owner::Existing(i)) => {
                problems.add(format!(
                    "{}:{}: term {} is also defined in {} (as {}); the definitions.yml term wins and this one is not read",
                    raw.path,
                    raw.line,
                    show(&raw.name),
                    existing[*i].location,
                    show(&existing[*i].name)
                ));
                continue;
            }
            Some(Owner::Glossary(i)) => {
                let other: &(usize, Raw) = &kept[*i];
                problems.add(format!(
                    "{}:{}: term {} is already defined at {}:{}; this one is not read",
                    raw.path,
                    raw.line,
                    show(&raw.name),
                    other.1.path,
                    other.1.line
                ));
                continue;
            }
            None => {}
        }
        let at = kept.len();
        owners.insert(key.clone(), Owner::Glossary(at));
        slugs.insert(id, Owner::Glossary(at));
        let mut synonyms: Vec<String> = Vec::new();
        for synonym in std::mem::take(&mut raw.synonyms) {
            let lower = synonym.to_lowercase();
            if lower == key {
                continue;
            }
            if owners.contains_key(&lower) {
                problems.add(format!(
                    "{}:{}: term {}: the synonym {} already names another term; not used",
                    raw.path,
                    raw.line,
                    show(&raw.name),
                    show(&synonym)
                ));
                continue;
            }
            owners.insert(lower, Owner::Glossary(at));
            synonyms.push(synonym);
        }
        raw.synonyms = synonyms;
        counts[file].1 += 1;
        kept.push((file, raw));
    }
    // Nodes: the glossary terms, then the existing ones, which use nothing.
    let n = kept.len();
    let mut edges: Vec<Vec<u32>> = vec![Vec::new(); n + existing.len()];
    let mut direct: Vec<Vec<String>> = vec![Vec::new(); n];
    for (at, (_, raw)) in kept.iter().enumerate() {
        for used in &raw.uses {
            let target = match owners
                .get(&used.to_lowercase())
                .or_else(|| slugs.get(&slug(used)))
            {
                Some(Owner::Glossary(i)) => *i,
                Some(Owner::Existing(i)) => n + *i,
                None => {
                    problems.add(format!(
                        "{}:{}: term {} uses {}, which no term defines",
                        raw.path,
                        raw.line,
                        show(&raw.name),
                        show(used)
                    ));
                    continue;
                }
            };
            if target == at {
                problems.add(format!(
                    "{}:{}: term {} uses itself",
                    raw.path,
                    raw.line,
                    show(&raw.name)
                ));
            } else if !edges[at].contains(&(target as u32)) {
                edges[at].push(target as u32);
                direct[at].push(name_of(&kept, existing, target));
            }
        }
    }
    for cycle in uses::cycles(&edges) {
        let first = cycle[0] as usize;
        let shown: Vec<String> = cycle
            .iter()
            .chain(std::iter::once(&cycle[0]))
            .take(11)
            .map(|&i| name_of(&kept, existing, i as usize))
            .map(|name| short(&name))
            .collect();
        let more = if cycle.len() > 10 { " ..." } else { "" };
        problems.add(format!(
            "{}:{}: term {} is in a cycle of uses ({}{more})",
            kept[first].1.path,
            kept[first].1.line,
            show(&kept[first].1.name),
            shown.join(" -> ")
        ));
    }
    let terms = kept
        .iter()
        .zip(direct)
        .map(|((_, raw), direct)| Term {
            name: raw.name.clone(),
            text: raw.text.clone(),
            path: raw.path.clone(),
            line: raw.line,
            synonyms: raw.synonyms.clone(),
            uses: direct,
        })
        .collect();
    Glossary {
        terms,
        problems: problems.finish(),
        counts,
    }
}

fn name_of(kept: &[(usize, Raw)], existing: &[Existing], index: usize) -> String {
    match kept.get(index) {
        Some((_, raw)) => raw.name.clone(),
        None => existing[index - kept.len()].name.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn file(path: &str, text: &str) -> (String, Vec<u8>) {
        (path.to_owned(), text.as_bytes().to_vec())
    }

    fn names(glossary: &Glossary) -> Vec<&str> {
        glossary.terms.iter().map(|t| t.name.as_str()).collect()
    }

    #[test]
    fn json_lines_yaml_and_csv_give_the_same_terms() {
        let jsonl = file(
            "g.jsonl",
            "{\"name\":\"Net revenue\",\"description\":\"Revenue less refunds.\",\"formula\":\"gross - refunds\",\"synonyms\":[\"NR\"],\"uses\":[\"Gross revenue\"]}\n\n{\"name\":\"Gross revenue\",\"definition\":\"All sales.\",\"acronym\":\"GR\"}\n",
        );
        let yaml = file(
            "g.yml",
            "terms:\n  - name: Net revenue\n    description: Revenue less refunds.\n    formula: gross - refunds\n    synonyms: [NR]\n    uses: [Gross revenue]\n  - name: Gross revenue\n    definition: All sales.\n    acronym: GR\n",
        );
        let csv = file(
            "g.csv",
            "name,description,formula,synonyms,uses,definition,acronym\nNet revenue,Revenue less refunds.,gross - refunds,NR,Gross revenue,,\n\"Gross revenue\",,,,,All sales.,GR\n",
        );
        let a = read(&[jsonl], &[]);
        let b = read(&[yaml], &[]);
        let c = read(&[csv], &[]);
        assert!(a.problems.is_empty(), "{:?}", a.problems);
        assert_eq!(names(&a), ["Net revenue", "Gross revenue"]);
        let key = |g: &Glossary| {
            g.terms
                .iter()
                .map(|t| {
                    (
                        t.name.clone(),
                        t.text.clone(),
                        t.synonyms.clone(),
                        t.uses.clone(),
                    )
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(key(&a), key(&b));
        assert_eq!(key(&a), key(&c));
        assert_eq!(
            a.terms[0].text,
            "Revenue less refunds. Formula: gross - refunds"
        );
        assert_eq!(a.terms[1].synonyms, ["GR"]);
    }

    #[test]
    fn a_definitions_term_wins_and_the_glossary_says_so() {
        let existing = [Existing {
            name: "Revenue".into(),
            synonyms: vec!["Turnover".into()],
            location: "definitions.yml:3".into(),
        }];
        let g = read(
            &[file(
                "g.jsonl",
                "{\"name\":\"revenue\",\"description\":\"x\"}\n{\"name\":\"Margin\",\"description\":\"y\",\"uses\":[\"Turnover\"],\"synonyms\":[\"Turnover\"]}\n",
            )],
            &existing,
        );
        assert_eq!(names(&g), ["Margin"]);
        assert_eq!(g.terms[0].uses, ["Revenue"]);
        assert!(g.terms[0].synonyms.is_empty());
        assert!(
            g.problems[0].contains("definitions.yml term wins"),
            "{:?}",
            g.problems
        );
        assert!(g.problems[0].starts_with("g.jsonl:1:"));
        assert!(g.problems[1].contains("synonym"));
    }

    #[test]
    fn unknown_terms_self_use_and_cycles_are_problems() {
        let g = read(
            &[file(
                "g.jsonl",
                "{\"name\":\"A\",\"description\":\"a\",\"uses\":[\"B\",\"Nowhere\",\"A\"]}\n{\"name\":\"B\",\"description\":\"b\",\"uses\":[\"C\"]}\n{\"name\":\"C\",\"description\":\"c\",\"uses\":[\"A\"]}\n",
            )],
            &[],
        );
        let text = g.problems.join("\n");
        assert!(text.contains("g.jsonl:1: term \"A\" uses \"Nowhere\", which no term defines"));
        assert!(text.contains("g.jsonl:1: term \"A\" uses itself"));
        assert!(
            text.contains("g.jsonl:1: term \"A\" is in a cycle of uses (A -> B -> C -> A)"),
            "{text}"
        );
    }

    #[test]
    fn bad_lines_and_entries_are_problems_and_the_rest_are_read() {
        let g = read(
            &[file(
                "g.jsonl",
                "not json\n[1]\n{\"description\":\"no name\"}\n{\"name\":\"Bare\"}\n{\"name\":\"Ok\",\"description\":\"fine\",\"uses\":{\"a\":1}}\n{\"name\":\"Ok\",\"description\":\"again\"}\n",
            )],
            &[],
        );
        assert_eq!(names(&g), ["Ok"]);
        let text = g.problems.join("\n");
        for expected in [
            "g.jsonl:1: not valid JSON",
            "g.jsonl:2: expected one JSON object a line",
            "g.jsonl:3: an entry has no `name`",
            "g.jsonl:4: term \"Bare\" has no description",
            "g.jsonl:5: `uses` is an object, not text",
            "g.jsonl:6: term \"Ok\" is already defined at g.jsonl:5",
        ] {
            assert!(text.contains(expected), "{expected} in {text}");
        }
    }

    #[test]
    fn a_file_of_another_kind_and_invalid_yaml_are_problems() {
        let g = read(
            &[
                file("g.txt", "x"),
                file("bad.yml", "a: [1, 2\n"),
                file("scalar.yml", "just text\n"),
            ],
            &[],
        );
        assert!(g.terms.is_empty());
        assert!(g.problems[0].starts_with("g.txt: not a glossary file"));
        assert!(g.problems[1].starts_with("bad.yml:"));
        assert!(g.problems[2].starts_with("scalar.yml:1: expected a list of terms"));
    }

    #[test]
    fn csv_quotes_line_breaks_and_delimiters() {
        let g = read(
            &[file(
                "g.csv",
                "term;description;uses\n\"Multi, word\";\"line one\nline \"\"two\"\"\";\nSecond;two;\"Multi, word\"\n",
            )],
            &[],
        );
        assert_eq!(names(&g), ["Multi, word", "Second"]);
        assert_eq!(g.terms[0].text, "line one\nline \"two\"");
        assert_eq!(g.terms[1].line, 4);
        assert_eq!(g.terms[1].uses, ["Multi, word"]);
    }

    #[test]
    fn hostile_text_is_bounded() {
        let long = "x".repeat(MAX_NAME + 1);
        let big = format!(
            "{{\"name\":\"T\",\"description\":\"{}\"}}\n",
            "d".repeat(MAX_TEXT * 2)
        );
        let g = read(
            &[
                file(
                    "a.jsonl",
                    &format!("{{\"name\":\"{long}\",\"description\":\"d\"}}\n"),
                ),
                file("b.jsonl", &big),
                file(
                    "c.jsonl",
                    "{\"name\":\"N\\u0000\\u202eame\",\"description\":\"d\\u0007e\"}\n",
                ),
                file("d.yml", &format!("- {}\n", "[".repeat(10_000))),
            ],
            &[],
        );
        assert_eq!(g.terms[0].text.chars().count(), MAX_TEXT);
        assert_eq!(g.terms[1].name, "N ame");
        assert!(!g.terms[1].text.contains('\u{7}'));
        assert!(g.problems.iter().any(|p| p.contains("longer than 200")));
        assert!(g.problems.iter().any(|p| p.starts_with("d.yml")));
    }

    #[test]
    fn a_flood_of_problems_is_counted_not_listed() {
        let text = "bad\n".repeat(MAX_PROBLEMS + 50);
        let g = read(&[file("g.jsonl", &text)], &[]);
        assert_eq!(g.problems.len(), MAX_PROBLEMS + 1);
        assert_eq!(g.problems.last().unwrap(), "50 more problems are not shown");
    }

    #[test]
    fn a_dense_glossary_costs_bounded_work() {
        // Every term uses the next hundred: the closures are large but the work is capped.
        let mut text = String::new();
        for i in 0..3000 {
            let uses: Vec<String> = (1..=100).map(|k| format!("\"T{}\"", i + k)).collect();
            text += &format!(
                "{{\"name\":\"T{i}\",\"description\":\"d\",\"uses\":[{}]}}\n",
                uses.join(",")
            );
        }
        let g = read(&[file("g.jsonl", &text)], &[]);
        assert_eq!(g.terms.len(), 3000);
    }

    #[test]
    fn a_csv_field_that_ends_inside_a_multi_byte_character_is_not_cut() {
        let mut data = b"name,description\nA,".to_vec();
        data.extend(vec![b'x'; MAX_LINE - 1]);
        data.extend("\u{20ac}\n".as_bytes());
        data.extend(b"B,fine\n");
        let g = read(&[("g.csv".to_owned(), data)], &[]);
        assert_eq!(names(&g), ["B"]);
        assert!(g.problems[0].contains("longer than"));
    }

    #[test]
    fn names_with_one_node_id_are_one_term_and_definitions_win_by_id() {
        let existing = [Existing {
            name: "Net revenue".into(),
            synonyms: vec![],
            location: "definitions.yml:2".into(),
        }];
        let g = read(
            &[file(
                "g.jsonl",
                "{\"name\":\"Net-revenue\",\"description\":\"x\"}\n{\"name\":\"A B\",\"description\":\"a\"}\n{\"name\":\"A-B\",\"description\":\"b\"}\n{\"name\":\"C\",\"description\":\"c\",\"uses\":[\"A-B\",\"net-revenue\"]}\n",
            )],
            &existing,
        );
        assert_eq!(names(&g), ["A B", "C"]);
        assert_eq!(g.terms[1].uses, ["A B", "Net revenue"]);
        assert!(g.problems[0].contains("the definitions.yml term wins"));
        assert!(g.problems[1].contains("already defined at g.jsonl:2"));
        assert_eq!(slug("  Net -- revenue!"), "net_revenue");
        assert_eq!(slug("!!!"), "term");
    }

    #[test]
    fn yaml_aliases_do_not_multiply_the_bytes_copied() {
        let big = "x".repeat(MAX_TEXT * 4);
        let mut text = format!("- &big \"{big}\"\n");
        for i in 0..2000 {
            text +=
                &format!("- {{name: T{i}, description: *big, synonyms: [*big], uses: [*big]}}\n");
        }
        let g = read(&[file("g.yml", &text)], &[]);
        assert!(g.terms.len() < 500, "{}", g.terms.len());
        let shown: usize = g.problems.iter().map(String::len).sum();
        assert!(shown < 200_000, "{shown}");
        assert!(
            g.problems
                .iter()
                .any(|p| p.contains("far larger than the file"))
        );
    }

    #[test]
    fn a_chain_stores_its_uses_but_no_closure() {
        let mut text = String::new();
        for i in 0..4000 {
            text += &format!(
                "{{\"name\":\"Term number {i:030}\",\"description\":\"d\",\"uses\":[\"Term number {:030}\"]}}\n",
                i + 1
            );
        }
        let g = read(&[file("g.jsonl", &text)], &[]);
        let stored: usize = g
            .terms
            .iter()
            .map(|t| t.uses.iter().map(String::len).sum::<usize>())
            .sum();
        assert!(stored < 4000 * 100);
    }

    #[test]
    fn a_quote_inside_a_csv_field_is_text_and_a_quote_never_closed_is_reported() {
        let g = read(
            &[file(
                "g.csv",
                "name,description\nScreen,Size in inches (5\")\nRevenue,Money in.\nCost,The \"net\" amount\n",
            )],
            &[],
        );
        assert_eq!(names(&g), ["Screen", "Revenue", "Cost"]);
        assert_eq!(g.terms[0].text, "Size in inches (5\")");
        assert_eq!(g.terms[2].text, "The \"net\" amount");
        assert!(g.problems.is_empty(), "{:?}", g.problems);
        let g = read(
            &[file(
                "g.csv",
                "name,description\nA,fine\nB,\"open\nC,lost\n",
            )],
            &[],
        );
        assert_eq!(names(&g), ["A"]);
        assert_eq!(
            g.problems,
            ["g.csv:3: a quote is never closed; the rest of the file is not read"]
        );
    }

    #[test]
    fn a_space_before_a_quote_still_opens_it() {
        let g = read(
            &[file(
                "g.csv",
                "name, description\nRevenue, \"Money in, net\"\nCost, \"Money out\"\n",
            )],
            &[],
        );
        assert_eq!(names(&g), ["Revenue", "Cost"]);
        assert_eq!(g.terms[0].text, "Money in, net");
        assert_eq!(g.terms[1].text, "Money out");
        assert!(g.problems.is_empty(), "{:?}", g.problems);
    }

    proptest::proptest! {
        #[test]
        fn no_bytes_make_the_reader_panic(
            bytes in proptest::collection::vec(proptest::prelude::any::<u8>(), 0..4096),
            extension in proptest::sample::select(vec!["jsonl", "ndjson", "yml", "yaml", "csv", "tsv"]),
        ) {
            let _ = read(&[(format!("g.{extension}"), bytes)], &[]);
        }

        #[test]
        fn no_text_with_structure_makes_the_reader_panic(
            text in "[a-z\"{}\\[\\]:,;|\\n\\r \u{20ac}\u{0}-]{0,600}",
            extension in proptest::sample::select(vec!["jsonl", "yml", "csv"]),
        ) {
            let _ = read(&[(format!("g.{extension}"), text.into_bytes())], &[]);
        }
    }
}

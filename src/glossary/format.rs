//! The three file formats of a glossary, each read into the same raw entries: JSON Lines (one
//! object a line), YAML (a list of entries, or a mapping with the list under `terms`, `glossary`
//! or `entries`) and CSV (a header of field names, then a record each, read by the CSV reader of
//! `datafile`). A line, an entry or a record that cannot be read is a problem and the rest are
//! still read. Every text is cut and counted against the budget of [`Problems`] as it is copied
//! out of the file.

use std::borrow::Cow;

use super::{
    EXTENSIONS, MAX_ENTRIES, MAX_LINE, MAX_LIST, MAX_NAME, MAX_TEXT, Problems, Raw, Value, entry,
};
use crate::datafile::csv;
use crate::json::tape::{Doc, Kind, Tape};
use crate::yaml::Limits;
use crate::yaml::compose::{Body, Composer, Document, NodeId};
use crate::yaml::resolve::Tag;

/// The longest key that names a field; a longer one is skipped without being copied.
const MAX_KEY: usize = 16;

/// The format a file name says, by its extension.
pub fn format_of(path: &str) -> Option<&'static str> {
    let lower = path.to_ascii_lowercase();
    let extension = lower.rsplit_once('.')?.1;
    EXTENSIONS
        .iter()
        .find(|(known, _)| *known == extension)
        .map(|(_, format)| *format)
}

pub fn read(path: &str, format: &str, bytes: &[u8], problems: &mut Problems) -> Vec<Raw> {
    match format {
        "jsonl" => lines(path, bytes, problems),
        "yaml" => yaml(path, bytes, problems),
        _ => csv_file(path, bytes, problems),
    }
}

fn exhausted(path: &str, line: usize, problems: &mut Problems) {
    problems.add(format!(
        "{path}:{line}: the text of the entries is far larger than the file (aliases?); the rest are not read"
    ));
}

// JSON Lines

fn scalar(doc: Doc<'_>, value: usize, limit: usize, problems: &mut Problems) -> Value {
    match doc.kind(value) {
        Kind::String => Value::Text(problems.take(&doc.text(value), limit)),
        Kind::Number => Value::Text(problems.take(doc.number_text(value).0, limit)),
        Kind::True => Value::Text("true".into()),
        Kind::False => Value::Text("false".into()),
        Kind::Null => Value::Null,
        Kind::Object => Value::Bad("an object"),
        Kind::Array => Value::Bad("a list"),
    }
}

fn json_value(doc: Doc<'_>, value: usize, problems: &mut Problems) -> Value {
    if doc.kind(value) != Kind::Array {
        return scalar(doc, value, MAX_TEXT + 1, problems);
    }
    let mut items = Vec::new();
    for item in doc.items(value).take(MAX_LIST + 1) {
        match scalar(doc, item, MAX_NAME, problems) {
            Value::Text(text) => items.push(text),
            Value::Null => {}
            _ => return Value::Bad("a list of something other than text"),
        }
    }
    Value::List(items)
}

fn lines(path: &str, bytes: &[u8], problems: &mut Problems) -> Vec<Raw> {
    let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
    let mut out = Vec::new();
    for (number, line) in bytes.split(|&b| b == b'\n').enumerate() {
        let number = number + 1;
        let line = line.strip_suffix(b"\r").unwrap_or(line);
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        if out.len() >= MAX_ENTRIES {
            problems.add(format!(
                "{path}:{number}: more than {MAX_ENTRIES} entries; the rest are not read"
            ));
            break;
        }
        if problems.spent() {
            exhausted(path, number, problems);
            break;
        }
        if line.len() > MAX_LINE {
            problems.add(format!(
                "{path}:{number}: a line longer than {MAX_LINE} bytes is not read"
            ));
            continue;
        }
        let tape = match Tape::parse(line) {
            Ok(tape) => tape,
            Err(error) => {
                problems.add(format!(
                    "{path}:{number}: not valid JSON: {}",
                    error.message
                ));
                continue;
            }
        };
        let doc = tape.doc(line);
        if doc.kind(0) != Kind::Object {
            problems.add(format!("{path}:{number}: expected one JSON object a line"));
            continue;
        }
        let mut fields = Vec::new();
        for (key, value) in doc.members(0) {
            if doc.raw(key).len() > MAX_KEY * 6 {
                continue;
            }
            let name = doc.text(key);
            if name.len() <= MAX_KEY {
                fields.push((name.into_owned(), json_value(doc, value, problems)));
            }
        }
        out.extend(entry(path, number, fields, problems));
    }
    out
}

// YAML

fn yaml_value(document: &Document<'_>, id: NodeId, limit: usize, problems: &mut Problems) -> Value {
    let node = &document.nodes[id as usize];
    match &node.body {
        Body::Scalar(text) => {
            if node.tag == Tag::Null {
                Value::Null
            } else {
                Value::Text(problems.take(text, limit))
            }
        }
        Body::Mapping(_) => Value::Bad("a mapping"),
        Body::Sequence(items) => {
            let mut out = Vec::new();
            for item in items.iter().take(MAX_LIST + 1) {
                match yaml_value(document, *item, MAX_NAME, problems) {
                    Value::Text(text) => out.push(text),
                    Value::Null => {}
                    _ => return Value::Bad("a list of something other than text"),
                }
            }
            Value::List(out)
        }
    }
}

/// A scalar key short enough to name a field, borrowed.
fn key_of<'a>(document: &'a Document<'_>, id: NodeId) -> Option<&'a str> {
    match &document.nodes[id as usize].body {
        Body::Scalar(text) if text.len() <= MAX_KEY => Some(text),
        _ => None,
    }
}

fn yaml(path: &str, bytes: &[u8], problems: &mut Problems) -> Vec<Raw> {
    let text: Cow<'_, str> = match crate::yaml::reader::decode(bytes) {
        Ok(text) => text,
        Err(failure) => {
            problems.add(format!("{path}: not valid YAML: {}", failure.problem));
            return Vec::new();
        }
    };
    let document = match Composer::new(&text, Limits::DEFAULT, false).single() {
        Ok(Some(document)) => document,
        Ok(None) => return Vec::new(),
        Err(failure) => {
            let line = failure.problem_mark.map_or(1, |mark| mark.line + 1);
            problems.add(format!(
                "{path}:{line}: not valid YAML: {}",
                failure.problem
            ));
            return Vec::new();
        }
    };
    let root = &document.nodes[document.root as usize];
    let list = match &root.body {
        Body::Sequence(_) => Some(document.root),
        Body::Mapping(pairs) => pairs
            .iter()
            .find(|(key, value)| {
                matches!(
                    key_of(&document, *key),
                    Some("terms" | "glossary" | "entries")
                ) && matches!(document.nodes[*value as usize].body, Body::Sequence(_))
            })
            .map(|(_, value)| *value),
        Body::Scalar(_) => None,
    };
    let Some(Body::Sequence(items)) = list.map(|id| &document.nodes[id as usize].body) else {
        let line = root.mark.line + 1;
        problems.add(format!(
            "{path}:{line}: expected a list of terms, or a mapping with them under `terms`"
        ));
        return Vec::new();
    };
    let mut out = Vec::new();
    for item in items {
        let node = &document.nodes[*item as usize];
        let line = node.mark.line + 1;
        if out.len() >= MAX_ENTRIES {
            problems.add(format!(
                "{path}:{line}: more than {MAX_ENTRIES} entries; the rest are not read"
            ));
            break;
        }
        if problems.spent() {
            exhausted(path, line, problems);
            break;
        }
        let Body::Mapping(pairs) = &node.body else {
            problems.add(format!("{path}:{line}: an entry must be a mapping"));
            continue;
        };
        let mut fields = Vec::new();
        for (key, value) in pairs {
            if let Some(name) = key_of(&document, *key) {
                fields.push((
                    name.to_owned(),
                    yaml_value(&document, *value, MAX_TEXT + 1, problems),
                ));
            }
        }
        out.extend(entry(path, line, fields, problems));
    }
    out
}

// CSV

/// Whether a column holds a list: its items are between semicolons.
fn is_list(name: &str) -> bool {
    matches!(
        name,
        "synonyms" | "synonym" | "aliases" | "acronym" | "acronyms" | "uses"
    )
}

fn csv_file(path: &str, bytes: &[u8], problems: &mut Problems) -> Vec<Raw> {
    let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
    let bytes = bytes.trim_ascii_start();
    let Some(head) = csv::first_record(bytes, None) else {
        problems.add(format!("{path}:1: a quote in the header is never closed"));
        return Vec::new();
    };
    let delimiter = if path.to_ascii_lowercase().ends_with(".tsv") {
        b'\t'
    } else {
        csv::sniff(head)
    };
    let mut records = csv::records(bytes, delimiter);
    let Some((line, header, _)) = records.next() else {
        return Vec::new();
    };
    let Some(names) = header
        .len()
        .le(&MAX_LINE)
        .then(|| csv::fields(header, delimiter))
        .flatten()
    else {
        problems.add(format!(
            "{path}:{line}: the header is too long or not UTF-8 text"
        ));
        return Vec::new();
    };
    let names: Vec<String> = names.iter().map(|name| name.to_lowercase()).collect();
    let mut out = Vec::new();
    for (line, record, open) in records {
        if out.len() >= MAX_ENTRIES {
            problems.add(format!(
                "{path}:{line}: more than {MAX_ENTRIES} entries; the rest are not read"
            ));
            break;
        }
        if problems.spent() {
            exhausted(path, line, problems);
            break;
        }
        if let Some(opened) = open {
            problems.add(format!(
                "{path}:{opened}: a quote is never closed; the rest of the file is not read"
            ));
            break;
        }
        if record.len() > MAX_LINE {
            problems.add(format!(
                "{path}:{line}: a record longer than {MAX_LINE} bytes is not read"
            ));
            continue;
        }
        let Some(values) = csv::fields(record, delimiter) else {
            problems.add(format!("{path}:{line}: not UTF-8 text"));
            continue;
        };
        let mut fields: Vec<(String, Value)> = Vec::new();
        for (name, value) in names.iter().zip(values) {
            if name.is_empty() || value.is_empty() || name.len() > MAX_KEY {
                continue;
            }
            let value = if is_list(name) {
                Value::List(
                    value
                        .split(';')
                        .map(str::trim)
                        .filter(|item| !item.is_empty())
                        .take(MAX_LIST + 1)
                        .map(|item| problems.take(item, MAX_NAME))
                        .collect(),
                )
            } else {
                Value::Text(problems.take(&value, MAX_TEXT + 1))
            };
            fields.push((name.clone(), value));
        }
        out.extend(entry(path, line, fields, problems));
    }
    out
}

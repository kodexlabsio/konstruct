//! The columns of a CSV file, from its first record, named as DuckDB's reader names them: a field
//! with no name is `column<i>`, a name met again gets `_1`, `_2`, ... after it, and a file read
//! without a header has `column0`, `column1`, ...

use std::collections::{HashMap, HashSet};

use super::Column;

/// How much of a file is read for its first record.
pub const MAX_HEAD: usize = 1 << 20;
/// The most fields a header has, and the most bytes it takes, before the file is taken for no CSV.
pub const MAX_FIELDS: usize = 20_000;
pub const MAX_RECORD: usize = 1 << 18;

/// The delimiters a file is read with when none is given, in the order a tie is broken.
const CANDIDATES: [u8; 4] = *b",\t;|";

/// The columns of the CSV text that starts with `head`; `None` when it has no complete first
/// record, or that record is not text.
pub fn columns(head: &[u8], delimiter: Option<u8>, header: bool) -> Option<Vec<Column>> {
    let head = head.strip_prefix(b"\xef\xbb\xbf").unwrap_or(head);
    let line = first_record(head, delimiter)?;
    if line.len() > MAX_RECORD {
        return None;
    }
    let delimiter = delimiter.unwrap_or_else(|| sniff(line));
    let fields = fields(line, delimiter)?;
    if fields.is_empty() || (fields.len() == 1 && fields[0].is_empty()) || fields.len() > MAX_FIELDS
    {
        return None;
    }
    // The name of each field, as DuckDB gives it: without control characters, which no column of
    // a table has and a terminal or a log would act on.
    let names = fields.into_iter().enumerate().map(|(i, field)| {
        let field: String = field.chars().filter(|c| !c.is_control()).collect();
        if !header || field.is_empty() {
            format!("column{i}")
        } else {
            field
        }
    });
    // The numbered forms taken so far, in lower case, and how far each name has been numbered, so
    // that a name met again costs the numbers it has not tried, not a scan of every name before it.
    let mut taken: HashSet<String> = HashSet::new();
    let mut counts: HashMap<String, usize> = HashMap::new();
    let mut found = Vec::new();
    for name in names {
        let mut unique = name.clone();
        let count = counts.entry(name.to_ascii_lowercase()).or_insert(0);
        while !taken.insert(unique.to_ascii_lowercase()) {
            *count += 1;
            unique = format!("{name}_{count}");
        }
        found.push((unique, String::new()));
    }
    Some(found)
}

/// Whether `byte` is a space or a tab: before a quote, it leaves the field not yet begun, as a
/// reader that trims fields reads `a, "b, c"`.
fn blank(byte: u8) -> bool {
    byte == b' ' || byte == b'\t'
}

/// Whether `byte` ends a field: the `delimiter`, or any candidate when none is known.
fn ends_field(byte: u8, delimiter: Option<u8>) -> bool {
    match delimiter {
        Some(delimiter) => byte == delimiter,
        None => CANDIDATES.contains(&byte),
    }
}

/// The bytes of the first record, without its line end: a line end inside quotes belongs to the
/// record. As RFC 4180 has it, a quote opens quoting only at the start of a field; inside an
/// unquoted field it is an ordinary character. `None` when the record does not end within `head`
/// and `head` is a cut-off prefix.
pub(crate) fn first_record(head: &[u8], delimiter: Option<u8>) -> Option<&[u8]> {
    let mut quoted = false;
    let mut start = true;
    let mut at = 0;
    while at < head.len() {
        let byte = head[at];
        if quoted {
            if byte == b'"' {
                if head.get(at + 1) == Some(&b'"') {
                    at += 1;
                } else {
                    quoted = false;
                }
            }
        } else if byte == b'"' && start {
            quoted = true;
            start = false;
        } else if byte == b'\n' || byte == b'\r' {
            return Some(&head[..at]);
        } else {
            start = ends_field(byte, delimiter) || (start && blank(byte));
        }
        at += 1;
    }
    (head.len() < MAX_HEAD && !quoted).then_some(head)
}

/// The records of `data` read with `delimiter`, each with the line it starts on (from 1) and,
/// when its last quote is never closed, the line that quote opened on. A line end inside quotes
/// belongs to the record, `\r\n` is one line end, and a blank line is no record. A quote is
/// special only at the start of a field (RFC 4180); an unclosed one leaves the rest of `data` as
/// the record.
pub(crate) fn records(
    data: &[u8],
    delimiter: u8,
) -> impl Iterator<Item = (usize, &[u8], Option<usize>)> {
    let mut at = 0;
    let mut line = 1;
    std::iter::from_fn(move || {
        while at < data.len() {
            let start = at;
            let first = line;
            let mut quoted = false;
            let mut opened = 0;
            let mut field_start = true;
            let mut end = data.len();
            while at < data.len() {
                let byte = data[at];
                at += 1;
                if quoted {
                    if byte == b'\n' {
                        line += 1;
                    } else if byte == b'"' {
                        if data.get(at) == Some(&b'"') {
                            at += 1;
                        } else {
                            quoted = false;
                        }
                    }
                } else if byte == b'"' && field_start {
                    quoted = true;
                    opened = line;
                    field_start = false;
                } else if byte == b'\n' || byte == b'\r' {
                    end = at - 1;
                    if byte == b'\r' && data.get(at) == Some(&b'\n') {
                        at += 1;
                    }
                    line += 1;
                    break;
                } else {
                    field_start = byte == delimiter || (field_start && blank(byte));
                }
            }
            let record = &data[start..end];
            if !record.iter().all(u8::is_ascii_whitespace) {
                return Some((first, record, quoted.then_some(opened)));
            }
        }
        None
    })
}

/// The candidate delimiter that occurs most often outside quotes in `line`.
pub(crate) fn sniff(line: &[u8]) -> u8 {
    let counts = CANDIDATES.map(|candidate| {
        let mut count = 0usize;
        let mut quoted = false;
        let mut start = true;
        let mut at = 0;
        while at < line.len() {
            let byte = line[at];
            if quoted {
                if byte == b'"' {
                    if line.get(at + 1) == Some(&b'"') {
                        at += 1;
                    } else {
                        quoted = false;
                    }
                }
            } else if byte == b'"' && start {
                quoted = true;
                start = false;
            } else {
                start = byte == candidate || (start && blank(byte));
                count += usize::from(byte == candidate);
            }
            at += 1;
        }
        count
    });
    let mut best = 0;
    for i in 1..CANDIDATES.len() {
        if counts[i] > counts[best] {
            best = i;
        }
    }
    CANDIDATES[best]
}

/// The fields of one record: a quoted field may hold the delimiter and `""` for a quote.
pub(crate) fn fields(line: &[u8], delimiter: u8) -> Option<Vec<String>> {
    let mut found = Vec::new();
    let mut field = Vec::new();
    let mut quoted = false;
    let mut start = true;
    let mut at = 0;
    while at < line.len() {
        let byte = line[at];
        if quoted {
            if byte == b'"' {
                if line.get(at + 1) == Some(&b'"') {
                    field.push(b'"');
                    at += 1;
                } else {
                    quoted = false;
                }
            } else {
                field.push(byte);
            }
        } else if byte == b'"' && start {
            quoted = true;
            start = false;
        } else if byte == delimiter {
            found.push(String::from_utf8(std::mem::take(&mut field)).ok()?);
            start = true;
        } else {
            field.push(byte);
            start = start && blank(byte);
        }
        at += 1;
    }
    found.push(String::from_utf8(field).ok()?);
    Some(found.into_iter().map(|f| f.trim().to_owned()).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(head: &[u8], delimiter: Option<u8>, header: bool) -> Vec<String> {
        columns(head, delimiter, header)
            .unwrap()
            .into_iter()
            .map(|(n, _)| n)
            .collect()
    }

    #[test]
    fn the_header_names_the_columns_as_duckdb_does() {
        assert_eq!(
            names(b"a,b,,a\n1,2,3,4\n", None, true),
            ["a", "b", "column2", "a_1"]
        );
        assert_eq!(names(b"a,b\r\n1,2\r\n", None, true), ["a", "b"]);
        assert_eq!(names(b"\xef\xbb\xbfid;name\n", None, true), ["id", "name"]);
        assert_eq!(names(b"x|y|z", None, true), ["x", "y", "z"]);
        assert_eq!(names(b"x\ty", None, true), ["x", "y"]);
        assert_eq!(names(b"a,b", None, false), ["column0", "column1"]);
        assert_eq!(names(b"a;b,c", Some(b';'), true), ["a", "b,c"]);
    }

    #[test]
    fn a_quoted_name_may_hold_the_delimiter_and_a_quote() {
        assert_eq!(
            names(
                b"\"Station Name\",\"a,b\",\"say \"\"hi\"\"\"\n1,2,3",
                None,
                true
            ),
            ["Station Name", "a,b", "say \"hi\""]
        );
    }

    #[test]
    fn no_record_gives_no_columns() {
        assert!(columns(b"", None, true).is_none());
        assert!(columns(b"\n", None, true).is_none());
        assert!(columns(b"\"open", None, true).is_none());
        assert!(columns(b"\xff\xfe,a\n", None, true).is_none());
    }

    fn within<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> T {
        let (sender, receiver) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _ = sender.send(f());
        });
        receiver
            .recv_timeout(std::time::Duration::from_secs(20))
            .expect("took more than 20 seconds")
    }

    #[test]
    fn thousands_of_repeated_names_are_numbered_without_a_scan_for_each() {
        let mut head = vec![b'a'; 1];
        for _ in 1..4_000 {
            head.extend_from_slice(b",a");
        }
        head.push(b'\n');
        let found = within(move || names(&head, None, true));
        assert_eq!(found.len(), 4_000);
        assert_eq!(&found[..3], ["a", "a_1", "a_2"]);
        assert_eq!(found[3_999], "a_3999");
        // A name that is another's numbered form is numbered in its turn.
        assert_eq!(
            names(b"a,a,a_1,a_1\n", None, true),
            ["a", "a_1", "a_1_1", "a_1_2"]
        );
        assert_eq!(names(b"a,A,a\n", None, true), ["a", "A_1", "a_2"]);
    }

    #[test]
    fn a_header_with_too_many_fields_or_bytes_gives_no_columns() {
        let wide: Vec<u8> = (0..MAX_FIELDS + 1)
            .map(|i| format!("c{i}"))
            .collect::<Vec<_>>()
            .join(",")
            .into_bytes();
        assert!(within(move || columns(&wide, None, true)).is_none());
        let mut long = vec![b'x'; MAX_RECORD + 1];
        long.push(b'\n');
        assert!(columns(&long, None, true).is_none());
        let fine: Vec<u8> = (0..MAX_FIELDS)
            .map(|i| format!("c{i}"))
            .collect::<Vec<_>>()
            .join(",")
            .into_bytes();
        assert_eq!(names(&fine, None, true).len(), MAX_FIELDS);
    }

    #[test]
    fn control_bytes_are_not_part_of_a_name() {
        assert_eq!(
            names(b"a\x00b,c\x07d,\x01\n", None, true),
            ["ab", "cd", "column2"]
        );
        assert_eq!(
            names(b"\"two\nlines\",ok\n", None, true),
            ["twolines", "ok"]
        );
        assert_eq!(names(b"a\x1b[31mred,b\n", None, true), ["a[31mred", "b"]);
    }

    #[test]
    fn records_keep_quoted_line_ends_and_count_lines() {
        let data = b"a,b\r\n\"x\ny\",z\n\n  \nlast";
        let found: Vec<(usize, &[u8], Option<usize>)> = records(data, b',').collect();
        assert_eq!(
            found,
            vec![
                (1, &b"a,b"[..], None),
                (2, &b"\"x\ny\",z"[..], None),
                (6, &b"last"[..], None),
            ]
        );
    }

    #[test]
    fn a_quote_is_special_only_at_the_start_of_a_field() {
        // An inch mark and a quoted word inside unquoted fields are text.
        let data = b"name,description\nScreen,Size in inches (5\")\nRevenue,The \"net\" amount\n";
        let found: Vec<_> = records(data, b',').collect();
        assert_eq!(found.len(), 3);
        assert!(found.iter().all(|(_, _, open)| open.is_none()));
        assert_eq!(
            fields(found[1].1, b',').unwrap(),
            ["Screen", "Size in inches (5\")"]
        );
        assert_eq!(
            fields(found[2].1, b',').unwrap(),
            ["Revenue", "The \"net\" amount"]
        );
        // A quote at the start of a field still quotes, and a doubled one inside is a quote.
        assert_eq!(
            fields(b"\"a,b\",\"say \"\"hi\"\"\",c", b',').unwrap(),
            ["a,b", "say \"hi\"", "c"]
        );
        // A space or tab between the delimiter and the quote leaves the quote the start of the field.
        assert_eq!(
            fields(b"id, \"name, full\",x", b',').unwrap(),
            ["id", "name, full", "x"]
        );
        assert_eq!(fields(b"a,\t\"b,c\"", b',').unwrap(), ["a", "b,c"]);
        assert_eq!(
            first_record(b"id, \"a\nb\",x\ny", None),
            Some(&b"id, \"a\nb\",x"[..])
        );
        assert_eq!(sniff(b"id; \"a,b,c\"; x; y"), b';');
        let found: Vec<_> = records(b"n, d\nR, \"in,\nnet\"\nC, ok\n", b',').collect();
        assert_eq!(found.len(), 3);
        assert_eq!(fields(found[1].1, b',').unwrap(), ["R", "in,\nnet"]);
        assert_eq!(sniff(b"a;b;c;\"d,e,f\""), b';');
        assert_eq!(first_record(b"x,5\"\ny", None), Some(&b"x,5\""[..]));
        assert_eq!(
            first_record(b"x,\"a\nb\"\ny", None),
            Some(&b"x,\"a\nb\""[..])
        );
    }

    #[test]
    fn a_quote_never_closed_is_reported_with_the_line_it_opened_on() {
        let found: Vec<_> = records(b"a,b\nc,\"open\nmore\nstill", b',').collect();
        assert_eq!(found.len(), 2);
        assert_eq!(found[1].0, 2);
        assert_eq!(found[1].2, Some(2));
    }

    proptest::proptest! {
        #[test]
        fn no_bytes_make_the_reader_panic(bytes in proptest::collection::vec(proptest::prelude::any::<u8>(), 0..2048), delimiter in proptest::option::of(proptest::prelude::any::<u8>()), header in proptest::prelude::any::<bool>()) {
            let _ = columns(&bytes, delimiter, header);
        }
    }
}

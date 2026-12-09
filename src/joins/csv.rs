//! The columns of a CSV file the project ships, sketched in one pass over its rows.

use std::io::{BufReader, Read};
use std::path::Path;

use crate::datafile::{self, csv};

use super::{Builder, Sketch};

/// What reading a file may cost.
#[derive(Clone, Copy, Debug)]
pub struct Limits {
    /// Data rows read.
    pub rows: u64,
    /// Bytes read.
    pub bytes: u64,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            rows: 1_000_000,
            bytes: 512 << 20,
        }
    }
}

/// Splits records out of bytes as they arrive: a field ends at the delimiter, a record at a line
/// end outside quotes, and a quoted field holds the delimiter, line ends and `""` for a quote.
struct Records<'a> {
    delimiter: u8,
    field: Vec<u8>,
    quoted: bool,
    /// The previous byte, inside quotes, was a quote: either the end or half an escaped pair.
    closing: bool,
    /// The record is in progress (a bare `\n` after `\r` does not start another).
    in_record: bool,
    after_cr: bool,
    on_field: &'a mut dyn FnMut(usize, &[u8]),
    on_record: &'a mut dyn FnMut() -> bool,
    index: usize,
}

impl Records<'_> {
    fn end_field(&mut self) {
        (self.on_field)(self.index, &self.field);
        self.index += 1;
        self.field.clear();
    }

    /// Feeds `chunk`; false when the record callback asked to stop.
    fn feed(&mut self, chunk: &[u8]) -> bool {
        for &byte in chunk {
            if self.after_cr {
                self.after_cr = false;
                if byte == b'\n' {
                    continue;
                }
            }
            if self.quoted {
                if self.closing {
                    self.closing = false;
                    if byte == b'"' {
                        self.field.push(b'"');
                        continue;
                    }
                    self.quoted = false;
                } else if byte == b'"' {
                    self.closing = true;
                    continue;
                } else {
                    self.field.push(byte);
                    continue;
                }
            }
            match byte {
                b'"' if self.field.is_empty() => {
                    self.quoted = true;
                    self.in_record = true;
                }
                b if b == self.delimiter => {
                    self.in_record = true;
                    self.end_field();
                }
                b'\n' | b'\r' => {
                    self.after_cr = byte == b'\r';
                    if self.in_record || !self.field.is_empty() {
                        self.end_field();
                        self.in_record = false;
                        self.index = 0;
                        if !(self.on_record)() {
                            return false;
                        }
                    }
                }
                _ => {
                    self.in_record = true;
                    self.field.push(byte);
                }
            }
        }
        true
    }

    fn finish(&mut self) {
        if self.in_record || !self.field.is_empty() {
            self.end_field();
            self.index = 0;
            (self.on_record)();
        }
    }
}

/// Sketches every column of the CSV file at `relative` under `root`, with the names the header
/// gives (or `column0`, ...); `None` when it is no regular file under real directories or no CSV.
pub fn sketch_file(
    root: &Path,
    relative: &str,
    k: usize,
    limits: Limits,
    delimiter: Option<u8>,
    header: bool,
) -> Option<Vec<(String, Sketch)>> {
    let (file, length) = datafile::open_regular(root, Path::new(relative))?;
    let mut reader = BufReader::with_capacity(1 << 16, file.take(limits.bytes));
    let mut head = vec![0u8; csv::MAX_HEAD];
    let mut got = 0;
    loop {
        // A short read is not the end of the file.
        let n = reader.read(&mut head[got..]).ok()?;
        if n == 0 {
            break;
        }
        got += n;
        if got == head.len() {
            break;
        }
    }
    head.truncate(got);
    let body = head.strip_prefix(b"\xef\xbb\xbf").unwrap_or(&head);
    let columns = csv::columns(body, delimiter, header)?;
    let delimiter = delimiter.unwrap_or_else(|| {
        let end = body
            .iter()
            .position(|b| matches!(b, b'\n' | b'\r'))
            .unwrap_or(body.len());
        csv::sniff(&body[..end])
    });
    let count = columns.len();
    let mut builders: Vec<Builder> = (0..count).map(|_| Builder::new(k)).collect();
    let skip_header = std::cell::Cell::new(header);
    let rows = std::cell::Cell::new(0u64);
    // The file is longer than what may be read, so the last record may be cut.
    let cut = length > limits.bytes;
    let truncated = std::cell::Cell::new(cut);
    {
        // A record's fields are held until it ends, so one cut short by a limit adds nothing.
        let row: std::cell::RefCell<Vec<Vec<u8>>> =
            std::cell::RefCell::new(vec![Vec::new(); count]);
        let seen = std::cell::RefCell::new(vec![false; count]);
        let builders = std::cell::RefCell::new(&mut builders);
        let mut on_field = |i: usize, bytes: &[u8]| {
            if i < count {
                let mut row = row.borrow_mut();
                row[i].clear();
                row[i].extend_from_slice(bytes);
                seen.borrow_mut()[i] = true;
            }
        };
        let mut on_record = || {
            let mut seen = seen.borrow_mut();
            if skip_header.get() {
                skip_header.set(false);
                seen.iter_mut().for_each(|s| *s = false);
                return true;
            }
            if rows.get() >= limits.rows {
                // A record past the limit: the column is a prefix of what the file holds.
                truncated.set(true);
                return false;
            }
            let row = row.borrow();
            let mut builders = builders.borrow_mut();
            for (i, was) in seen.iter_mut().enumerate() {
                if *was {
                    builders[i].add(&String::from_utf8_lossy(&row[i]));
                    *was = false;
                } else {
                    // A short record leaves its last columns null.
                    builders[i].add_null();
                }
            }
            rows.set(rows.get() + 1);
            true
        };
        let mut records = Records {
            delimiter,
            field: Vec::new(),
            quoted: false,
            closing: false,
            in_record: false,
            after_cr: false,
            on_field: &mut on_field,
            on_record: &mut on_record,
            index: 0,
        };
        let mut more = records.feed(body_with_bom(&head));
        let mut buffer = vec![0u8; 1 << 16];
        while more {
            let n = reader.read(&mut buffer).ok()?;
            if n == 0 {
                // The end of the file: its last record has no line end. After a byte limit it is
                // cut short, and left out.
                if !cut {
                    records.finish();
                }
                break;
            }
            more = records.feed(&buffer[..n]);
        }
    }
    Some(
        columns
            .into_iter()
            .zip(builders)
            .map(|((name, _), builder)| (name, builder.finish(truncated.get())))
            .collect(),
    )
}

fn body_with_bom(head: &[u8]) -> &[u8] {
    head.strip_prefix(b"\xef\xbb\xbf").unwrap_or(head)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn sketches(content: &str, header: bool) -> Vec<(String, Sketch)> {
        let dir = std::env::temp_dir().join(format!(
            "konstruct-joins-csv-{}-{}",
            std::process::id(),
            content.len()
        ));
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("t.csv"), content).unwrap();
        let found = sketch_file(&dir, "t.csv", 64, Limits::default(), None, header).unwrap();
        fs::remove_dir_all(&dir).unwrap();
        found
    }

    #[test]
    fn columns_are_sketched_with_quotes_nulls_and_short_records() {
        let found = sketches(
            "id,name,note\r\n1,\"Smith, A\",\"say \"\"hi\"\"\"\n2,Jones,\n3\n3,\"multi\nline\",x\n",
            true,
        );
        let names: Vec<&str> = found.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(names, ["id", "name", "note"]);
        let id = &found[0].1;
        assert_eq!((id.rows(), id.distinct(), id.is_integer()), (4, 3.0, true));
        assert_eq!(id.range(), Some((1, 3)));
        let name = &found[1].1;
        assert_eq!((name.rows(), name.nulls()), (3, 1));
        let note = &found[2].1;
        assert_eq!((note.rows(), note.nulls()), (2, 2));
    }

    #[test]
    fn a_row_limit_marks_the_columns_truncated() {
        let mut content = String::from("a\n");
        for i in 0..100 {
            content.push_str(&format!("{i}\n"));
        }
        let dir =
            std::env::temp_dir().join(format!("konstruct-joins-limit-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("t.csv"), content).unwrap();
        let limits = Limits {
            rows: 10,
            ..Limits::default()
        };
        let found = sketch_file(&dir, "t.csv", 64, limits, None, true).unwrap();
        fs::remove_dir_all(&dir).unwrap();
        assert_eq!(found[0].1.rows(), 10);
        assert!(found[0].1.is_truncated());
    }

    #[test]
    fn a_path_that_leaves_the_root_is_refused() {
        let dir = std::env::temp_dir();
        assert!(sketch_file(&dir, "../etc/passwd", 64, Limits::default(), None, true).is_none());
    }

    fn sketch_with(content: &str, limits: Limits) -> Vec<(String, Sketch)> {
        let dir = std::env::temp_dir().join(format!(
            "konstruct-joins-lim-{}-{}-{}",
            std::process::id(),
            content.len(),
            limits.bytes
        ));
        fs::create_dir_all(&dir).unwrap();
        fs::write(dir.join("t.csv"), content).unwrap();
        let found = sketch_file(&dir, "t.csv", 64, limits, None, true).unwrap();
        fs::remove_dir_all(&dir).unwrap();
        found
    }

    #[test]
    fn exactly_the_row_limit_is_not_truncated() {
        let content = "a\n1\n2\n3\n";
        let limits = Limits {
            rows: 3,
            ..Limits::default()
        };
        let found = sketch_with(content, limits);
        assert_eq!(found[0].1.rows(), 3);
        assert!(!found[0].1.is_truncated());
        let found = sketch_with(
            content,
            Limits {
                rows: 2,
                ..Limits::default()
            },
        );
        assert_eq!(found[0].1.rows(), 2);
        assert!(found[0].1.is_truncated());
    }

    #[test]
    fn a_byte_limit_marks_truncation_and_drops_the_partial_row() {
        let mut content = String::from("id,name\n");
        for i in 0..50 {
            content.push_str(&format!("{i},name{i}\n"));
        }
        // Cut inside a record: the field before the cut must not count either.
        let cut = content.find("30,name30").unwrap() + 4;
        let found = sketch_with(
            &content,
            Limits {
                bytes: cut as u64,
                ..Limits::default()
            },
        );
        assert!(found[0].1.is_truncated() && found[1].1.is_truncated());
        assert_eq!(found[0].1.rows(), 30);
        assert_eq!(found[1].1.rows(), 30);
        let whole = sketch_with(&content, Limits::default());
        assert!(!whole[0].1.is_truncated());
        assert_eq!(whole[0].1.rows(), 50);
    }
}

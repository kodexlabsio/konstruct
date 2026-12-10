//! Writing a drawn twin as CSV, one file per table, for DuckDB to load.
//!
//! Rows are rendered in batches on several threads and written in order, so the file is the
//! same whatever the thread count and a large table never sits in memory as text.

use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};

use super::generate::{Data, Drawn, DrawnTable, Twin};
use super::plan::civil;

const BATCH: usize = 32_768;

impl Drawn {
    /// The DuckDB type of the column.
    pub fn sql_type(&self) -> String {
        match &self.data {
            Data::Ids { text: None, .. } | Data::Int(_) => "BIGINT".to_string(),
            Data::Ids { text: Some(_), .. } | Data::Dict { .. } | Data::Pattern { .. } => {
                "VARCHAR".to_string()
            }
            Data::Decimal { scale, .. } => format!("DECIMAL(18,{scale})"),
            Data::Float(_) => "DOUBLE".to_string(),
            Data::Flag(_) => "BOOLEAN".to_string(),
            Data::Day(_) => "DATE".to_string(),
            Data::Moment(_) => "TIMESTAMP".to_string(),
        }
    }
}

fn push_int(out: &mut Vec<u8>, value: i64) {
    let mut digits = [0u8; 20];
    let mut at = digits.len();
    let mut rest = value.unsigned_abs();
    loop {
        at -= 1;
        digits[at] = b'0' + (rest % 10) as u8;
        rest /= 10;
        if rest == 0 {
            break;
        }
    }
    if value < 0 {
        out.push(b'-');
    }
    out.extend_from_slice(&digits[at..]);
}

fn push_padded(out: &mut Vec<u8>, value: u64, width: usize) {
    let mut digits = [0u8; 20];
    let mut at = digits.len();
    let mut rest = value;
    loop {
        at -= 1;
        digits[at] = b'0' + (rest % 10) as u8;
        rest /= 10;
        if rest == 0 {
            break;
        }
    }
    for _ in digits.len() - at..width {
        out.push(b'0');
    }
    out.extend_from_slice(&digits[at..]);
}

fn push_text(out: &mut Vec<u8>, text: &str) {
    if text.is_empty()
        || text
            .bytes()
            .any(|b| matches!(b, b',' | b'"' | b'\n' | b'\r'))
    {
        out.push(b'"');
        for b in text.bytes() {
            if b == b'"' {
                out.push(b'"');
            }
            out.push(b);
        }
        out.push(b'"');
    } else {
        out.extend_from_slice(text.as_bytes());
    }
}

fn push_day(out: &mut Vec<u8>, days: i64) {
    let (y, m, d) = civil(days);
    push_padded(out, y as u64, 4);
    out.push(b'-');
    push_padded(out, u64::from(m), 2);
    out.push(b'-');
    push_padded(out, u64::from(d), 2);
}

fn push_value(out: &mut Vec<u8>, data: &Data, row: usize) {
    match data {
        Data::Ids { values, text: None } | Data::Int(values) => push_int(out, values[row]),
        Data::Ids {
            values,
            text: Some(t),
        } => {
            out.extend_from_slice(t.prefix.as_bytes());
            push_padded(out, values[row].unsigned_abs(), t.width);
        }
        Data::Decimal { scale, units } => {
            let units = units[row];
            if *scale == 0 {
                push_int(out, units);
            } else {
                let factor = 10u64.pow(u32::from(*scale));
                if units < 0 {
                    out.push(b'-');
                }
                push_int(out, (units.unsigned_abs() / factor) as i64);
                out.push(b'.');
                push_padded(out, units.unsigned_abs() % factor, usize::from(*scale));
            }
        }
        Data::Float(values) => {
            let mut buffer = ryu::Buffer::new();
            out.extend_from_slice(buffer.format(values[row]).as_bytes());
        }
        Data::Dict { codes, dict } => push_text(out, &dict[codes[row] as usize]),
        Data::Pattern { prefix, indexes } => {
            out.extend_from_slice(prefix.as_bytes());
            out.push(b'_');
            push_int(out, i64::from(indexes[row]));
        }
        Data::Flag(values) => {
            out.extend_from_slice(if values[row] == 1 { b"true" } else { b"false" })
        }
        Data::Day(values) => push_day(out, i64::from(values[row])),
        Data::Moment(values) => {
            let seconds = values[row];
            push_day(out, seconds.div_euclid(86_400));
            out.push(b' ');
            let within = seconds.rem_euclid(86_400) as u64;
            push_padded(out, within / 3_600, 2);
            out.push(b':');
            push_padded(out, within / 60 % 60, 2);
            out.push(b':');
            push_padded(out, within % 60, 2);
        }
    }
}

fn render(table: &DrawnTable, rows: std::ops::Range<usize>) -> Vec<u8> {
    let mut out = Vec::with_capacity(rows.len() * table.columns.len() * 8);
    for row in rows {
        for (c, column) in table.columns.iter().enumerate() {
            if c > 0 {
                out.push(b',');
            }
            if column.nulls.as_ref().is_some_and(|n| n[row] != 0) {
                continue;
            }
            push_value(&mut out, &column.data, row);
        }
        out.push(b'\n');
    }
    out
}

/// Write `table` to `path` as CSV with a header row.
pub fn write_table(table: &DrawnTable, path: &Path) -> std::io::Result<()> {
    let mut file = BufWriter::with_capacity(1 << 20, File::create(path)?);
    let mut header = Vec::new();
    for (c, column) in table.columns.iter().enumerate() {
        if c > 0 {
            header.push(b',');
        }
        push_text(&mut header, &column.name);
    }
    header.push(b'\n');
    file.write_all(&header)?;
    let rows = usize::try_from(table.rows).map_err(std::io::Error::other)?;
    let threads = std::thread::available_parallelism()
        .map_or(1, usize::from)
        .min(4);
    let mut at = 0;
    while at < rows {
        let end = (at + BATCH * threads).min(rows);
        let ranges: Vec<_> = (at..end)
            .step_by(BATCH)
            .map(|s| s..(s + BATCH).min(end))
            .collect();
        let parts: Vec<Vec<u8>> = if ranges.len() == 1 {
            vec![render(table, ranges[0].clone())]
        } else {
            std::thread::scope(|scope| {
                let handles: Vec<_> = ranges
                    .into_iter()
                    .map(|r| scope.spawn(move || render(table, r)))
                    .collect();
                handles
                    .into_iter()
                    .map(|h| h.join().expect("a rendering thread panicked"))
                    .collect()
            })
        };
        for part in parts {
            file.write_all(&part)?;
        }
        at = end;
    }
    file.flush()
}

/// Write every table of `twin` into `directory` as `<n>.csv`, in the plan's order; returns the
/// paths in that order.
pub fn write_all(twin: &Twin, directory: &Path) -> std::io::Result<Vec<PathBuf>> {
    let mut paths = Vec::with_capacity(twin.tables.len());
    for (n, table) in twin.tables.iter().enumerate() {
        let path = directory.join(format!("{n}.csv"));
        write_table(table, &path)?;
        paths.push(path);
    }
    Ok(paths)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::twin::generate::{
        generate,
        tests::{ones, shop},
    };

    fn table(columns: Vec<(&str, Data, Option<Vec<u8>>)>, rows: u64) -> DrawnTable {
        DrawnTable {
            name: "t".into(),
            rows,
            columns: columns
                .into_iter()
                .map(|(name, data, nulls)| Drawn {
                    name: name.into(),
                    data,
                    nulls,
                })
                .collect(),
        }
    }

    #[test]
    fn each_kind_of_value_is_written_as_duckdb_reads_it() {
        let t = table(
            vec![
                (
                    "id",
                    Data::Ids {
                        values: vec![7, 8],
                        text: Some(crate::twin::plan::KeyText {
                            prefix: "ORD-".into(),
                            width: 5,
                        }),
                    },
                    None,
                ),
                ("n", Data::Int(vec![-4, 12]), None),
                (
                    "amount",
                    Data::Decimal {
                        scale: 2,
                        units: vec![-1_205, 7],
                    },
                    None,
                ),
                ("ratio", Data::Float(vec![0.5, 2.0]), None),
                (
                    "label",
                    Data::Dict {
                        codes: vec![0, 1],
                        dict: vec!["a,b".into(), "say \"hi\"".into()],
                    },
                    None,
                ),
                (
                    "email",
                    Data::Pattern {
                        prefix: "person".into(),
                        indexes: vec![3, 9],
                    },
                    Some(vec![0, 1]),
                ),
                ("flag", Data::Flag(vec![1, 0]), None),
                ("day", Data::Day(vec![0, 19_722]), None),
                ("at", Data::Moment(vec![86_400 + 3_661, 0]), None),
            ],
            2,
        );
        let text = String::from_utf8(render(&t, 0..2)).unwrap();
        assert_eq!(
            text,
            "ORD-00007,-4,-12.05,0.5,\"a,b\",person_3,true,1970-01-01,1970-01-02 01:01:01\n\
             ORD-00008,12,0.07,2.0,\"say \"\"hi\"\"\",,false,2023-12-31,1970-01-01 00:00:00\n"
        );
        assert_eq!(t.columns[2].sql_type(), "DECIMAL(18,2)");
        assert_eq!(t.columns[0].sql_type(), "VARCHAR");
    }

    #[test]
    fn a_table_is_written_with_a_header_and_every_row_in_order() {
        let plan = shop(10, 100_000);
        let twin = generate(&plan, &ones(&plan), 1.0).unwrap();
        let dir = std::env::temp_dir().join(format!("twin-write-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let paths = write_all(&twin, &dir).unwrap();
        let text = std::fs::read_to_string(&paths[1]).unwrap();
        let mut lines = text.lines();
        assert_eq!(lines.next().unwrap(), "id,customer_id,placed,shipped,total");
        let rest: Vec<&str> = lines.collect();
        assert_eq!(rest.len(), 100_000);
        assert!(rest[0].starts_with("ORD-00000001,"));
        assert!(rest[99_999].starts_with("ORD-00100000,"));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

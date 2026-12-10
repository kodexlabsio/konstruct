//! The edits of a redefinition, applied to the text of each file exactly, and the unified diff
//! that shows them.
//!
//! An edit replaces the bytes `start..end` of a file, which must be the text the edit expects to
//! find there, with new text. Edits to one file must not overlap. After the edits are applied,
//! the text outside them is compared, byte for byte, with the original's: a rewrite that touched
//! anything else is refused, not reported.

use std::collections::BTreeMap;
use std::fmt;

/// A replacement of the bytes `start..end` of the file `path`, which hold `old`, with `new`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Edit {
    pub path: String,
    pub start: usize,
    pub end: usize,
    pub old: String,
    pub new: String,
}

#[derive(Debug, PartialEq, Eq)]
pub enum PlanError {
    UnknownFile(String),
    OutOfRange {
        path: String,
        start: usize,
        end: usize,
    },
    NotOnBoundary {
        path: String,
        at: usize,
    },
    Mismatch {
        path: String,
        start: usize,
        expected: String,
        found: String,
    },
    Overlap {
        path: String,
        at: usize,
    },
    Touched {
        path: String,
    },
}

impl fmt::Display for PlanError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::UnknownFile(p) => write!(f, "{p}: not among the files given"),
            Self::OutOfRange { path, start, end } => {
                write!(f, "{path}: {start}..{end} is outside the file")
            }
            Self::NotOnBoundary { path, at } => {
                write!(f, "{path}: byte {at} is inside a character")
            }
            Self::Mismatch {
                path,
                start,
                expected,
                found,
            } => write!(
                f,
                "{path}: expected {expected:?} at byte {start}, found {found:?}"
            ),
            Self::Overlap { path, at } => write!(f, "{path}: two edits overlap at byte {at}"),
            Self::Touched { path } => write!(f, "{path}: text outside the edits changed"),
        }
    }
}

impl std::error::Error for PlanError {}

/// The files after the edits, and the diff.
#[derive(Debug, PartialEq, Eq)]
pub struct Applied {
    /// The new text of each file an edit changed.
    pub files: BTreeMap<String, String>,
    /// A unified diff of every changed file, in the order of their paths.
    pub diff: String,
}

/// Applies `edits` to `files` (path to text), after checking each.
pub fn apply(files: &BTreeMap<String, String>, edits: &[Edit]) -> Result<Applied, PlanError> {
    let mut by_file: BTreeMap<&str, Vec<&Edit>> = BTreeMap::new();
    for edit in edits {
        by_file.entry(&edit.path).or_default().push(edit);
    }
    let mut changed = BTreeMap::new();
    let mut diff = String::new();
    for (path, mut list) in by_file {
        let old = files
            .get(path)
            .ok_or_else(|| PlanError::UnknownFile(path.to_string()))?;
        list.sort_by_key(|e| (e.start, e.end));
        let new = splice(path, old, &list)?;
        if &new != old {
            diff.push_str(&unified(path, old, &new, &list));
            changed.insert(path.to_string(), new);
        }
    }
    Ok(Applied {
        files: changed,
        diff,
    })
}

fn splice(path: &str, old: &str, list: &[&Edit]) -> Result<String, PlanError> {
    let mut out = String::with_capacity(old.len());
    let mut at = 0;
    for edit in list {
        let (start, end) = (edit.start, edit.end);
        if start > end || end > old.len() {
            return Err(PlanError::OutOfRange {
                path: path.to_string(),
                start,
                end,
            });
        }
        for b in [start, end] {
            if !old.is_char_boundary(b) {
                return Err(PlanError::NotOnBoundary {
                    path: path.to_string(),
                    at: b,
                });
            }
        }
        if start < at {
            return Err(PlanError::Overlap {
                path: path.to_string(),
                at: start,
            });
        }
        if old[start..end] != edit.old {
            return Err(PlanError::Mismatch {
                path: path.to_string(),
                start,
                expected: edit.old.clone(),
                found: old[start..end].to_string(),
            });
        }
        out.push_str(&old[at..start]);
        out.push_str(&edit.new);
        at = end;
    }
    out.push_str(&old[at..]);
    // The check that does not trust the loop above: cut the edited spans out of both texts and
    // what is left must be the same.
    let mut cut_old = String::new();
    let mut cut_new = String::new();
    let (mut from_old, mut from_new) = (0, 0);
    for edit in list {
        cut_old.push_str(&old[from_old..edit.start]);
        let new_start = from_new + (edit.start - from_old);
        cut_new.push_str(&out[from_new..new_start]);
        from_old = edit.end;
        from_new = new_start + edit.new.len();
    }
    cut_old.push_str(&old[from_old..]);
    cut_new.push_str(&out[from_new..]);
    if cut_old != cut_new {
        return Err(PlanError::Touched {
            path: path.to_string(),
        });
    }
    Ok(out)
}

/// The lines of `text`, each with its line end.
fn lines(text: &str) -> Vec<&str> {
    text.split_inclusive('\n').collect()
}

/// The line, from 0, that holds byte `at`, given where each line of `text` starts: a search over
/// them, so that an edit on every line costs the lines, not their square.
fn line_index(text: &str, starts: &[usize], at: usize) -> usize {
    if at >= text.len() {
        // After the last line end, which is one past the last line when the text ends with one.
        return starts.len() - usize::from(!text.ends_with('\n') && !starts.is_empty());
    }
    starts.partition_point(|&s| s <= at).saturating_sub(1)
}

/// A changed run of lines: `old[o0..o1]` became `new[n0..n1]`.
#[derive(Clone, Copy, Debug)]
struct Change {
    o0: usize,
    o1: usize,
    n0: usize,
    n1: usize,
}

/// The diff of one file in unified form with three lines of context. The edits say which lines
/// changed, so no search for them is needed.
fn unified(path: &str, old: &str, new: &str, list: &[&Edit]) -> String {
    const CONTEXT: usize = 3;
    let (old_lines, new_lines) = (lines(old), lines(new));
    let starts: Vec<usize> = old_lines
        .iter()
        .scan(0, |at, l| {
            let here = *at;
            *at += l.len();
            Some(here)
        })
        .collect();
    // The runs of old lines the edits touch, merged where they meet, each with its edits.
    let mut runs: Vec<(usize, usize, Vec<&Edit>)> = Vec::new();
    for edit in list {
        let first = line_index(old, &starts, edit.start);
        let last = line_index(old, &starts, edit.end.saturating_sub(1).max(edit.start)) + 1;
        match runs.last_mut() {
            Some(run) if first <= run.1 => {
                run.1 = run.1.max(last);
                run.2.push(edit);
            }
            _ => runs.push((first, last, vec![edit])),
        }
    }
    let mut changes = Vec::new();
    let mut grown: isize = 0;
    for (o0, o1, edits) in runs {
        let o1 = o1.min(old_lines.len());
        let base = starts.get(o0).copied().unwrap_or(old.len());
        // Built forward, edit by edit (they are sorted and apart), so that an edit on every line
        // costs the text once, not once for each edit.
        let stop = starts.get(o1).copied().unwrap_or(old.len());
        let mut run = String::with_capacity(stop - base);
        let mut at = base;
        for edit in &edits {
            run.push_str(&old[at..edit.start]);
            run.push_str(&edit.new);
            at = edit.end;
        }
        run.push_str(&old[at..stop]);
        let n0 = (o0 as isize + grown) as usize;
        let n1 = n0 + lines(&run).len();
        grown += lines(&run).len() as isize - (o1 - o0) as isize;
        let mut change = Change { o0, o1, n0, n1 };
        // Lines that came out the same are context, not changes.
        while change.o0 < change.o1
            && change.n0 < change.n1
            && old_lines[change.o0] == new_lines[change.n0]
        {
            change.o0 += 1;
            change.n0 += 1;
        }
        while change.o0 < change.o1
            && change.n0 < change.n1
            && old_lines[change.o1 - 1] == new_lines[change.n1 - 1]
        {
            change.o1 -= 1;
            change.n1 -= 1;
        }
        changes.push(change);
    }
    let mut out = format!("--- a/{path}\n+++ b/{path}\n");
    let mut i = 0;
    while i < changes.len() {
        let mut j = i;
        while j + 1 < changes.len() && changes[j + 1].o0 <= changes[j].o1 + 2 * CONTEXT {
            j += 1;
        }
        let (first, last) = (changes[i], changes[j]);
        let before = first.o0.saturating_sub(CONTEXT);
        let after = (last.o1 + CONTEXT).min(old_lines.len());
        let shift = first.n0 as isize - first.o0 as isize;
        let new_start = (before as isize + shift) as usize;
        let new_end = last.n1 + (after - last.o1);
        let mut body = String::new();
        let mut at = before;
        for change in &changes[i..=j] {
            for line in &old_lines[at..change.o0] {
                push_line(&mut body, ' ', line);
            }
            for line in &old_lines[change.o0..change.o1] {
                push_line(&mut body, '-', line);
            }
            for line in &new_lines[change.n0..change.n1] {
                push_line(&mut body, '+', line);
            }
            at = change.o1;
        }
        for line in &old_lines[at..after] {
            push_line(&mut body, ' ', line);
        }
        out.push_str(&format!(
            "@@ -{} +{} @@\n",
            range(before, after - before),
            range(new_start, new_end - new_start)
        ));
        out.push_str(&body);
        i = j + 1;
    }
    out
}

fn push_line(out: &mut String, sign: char, line: &str) {
    out.push(sign);
    out.push_str(line);
    if !line.ends_with('\n') {
        out.push_str("\n\\ No newline at end of file\n");
    }
}

fn range(start: usize, count: usize) -> String {
    match count {
        1 => format!("{}", start + 1),
        0 => format!("{start},0"),
        _ => format!("{},{count}", start + 1),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn files(path: &str, text: &str) -> BTreeMap<String, String> {
        BTreeMap::from([(path.to_string(), text.to_string())])
    }

    fn edit(path: &str, text: &str, old: &str, new: &str) -> Edit {
        let start = text.find(old).unwrap();
        Edit {
            path: path.to_string(),
            start,
            end: start + old.len(),
            old: old.to_string(),
            new: new.to_string(),
        }
    }

    #[test]
    fn an_edit_changes_its_bytes_and_nothing_else() {
        let text = "a\r\nb  - 90 \t\n{{ x }}\n";
        let applied = apply(&files("f.sql", text), &[edit("f.sql", text, "90", "30")]).unwrap();
        assert_eq!(applied.files["f.sql"], "a\r\nb  - 30 \t\n{{ x }}\n");
    }

    #[test]
    fn the_diff_shows_the_changed_line_with_context() {
        let text = "one\ntwo\nthree\nfour\nfive\nsix\nseven\neight\n";
        let applied = apply(&files("f.sql", text), &[edit("f.sql", text, "four", "4")]).unwrap();
        assert_eq!(
            applied.diff,
            "--- a/f.sql\n+++ b/f.sql\n@@ -1,7 +1,7 @@\n one\n two\n three\n-four\n+4\n five\n six\n seven\n"
        );
    }

    #[test]
    fn two_edits_far_apart_make_two_hunks() {
        let mut text = String::from("alpha\n");
        for n in 0..20 {
            text.push_str(&format!("line {n}\n"));
        }
        text.push_str("omega\n");
        let edits = [
            edit("f", &text, "alpha", "ALPHA"),
            edit("f", &text, "omega", "OMEGA"),
        ];
        let applied = apply(&files("f", &text), &edits).unwrap();
        assert_eq!(applied.diff.matches("@@ -").count(), 2);
        assert!(applied.diff.contains("-alpha\n+ALPHA\n"));
        assert!(applied.diff.contains("-omega\n+OMEGA\n"));
    }

    #[test]
    fn an_edit_that_adds_lines_shifts_the_new_line_numbers() {
        let text = "a\nb\nc\nd\ne\nf\ng\nh\ni\nj\nk\nl\nm\nn\n";
        let edits = [edit("f", text, "b", "b1\nb2"), edit("f", text, "m", "M")];
        let applied = apply(&files("f", text), &edits).unwrap();
        assert!(applied.diff.contains("@@ -1,5 +1,6 @@"), "{}", applied.diff);
        assert!(
            applied.diff.contains("@@ -10,5 +11,5 @@"),
            "{}",
            applied.diff
        );
    }

    #[test]
    fn a_file_without_a_final_newline_is_marked() {
        let text = "x = 1\ny = 2";
        let applied = apply(&files("f", text), &[edit("f", text, "2", "3")]).unwrap();
        assert!(
            applied
                .diff
                .contains("-y = 2\n\\ No newline at end of file\n+y = 3\n\\ No newline")
        );
    }

    #[test]
    fn an_edit_is_refused_when_the_text_is_not_what_it_expects() {
        let text = "abc";
        let mut wrong = edit("f", text, "b", "x");
        wrong.old = "z".to_string();
        assert!(matches!(
            apply(&files("f", text), &[wrong]),
            Err(PlanError::Mismatch { .. })
        ));
    }

    #[test]
    fn overlapping_and_out_of_range_edits_are_refused() {
        let text = "abcdef";
        let a = edit("f", text, "bcd", "x");
        let b = edit("f", text, "cde", "y");
        assert!(matches!(
            apply(&files("f", text), &[a, b]),
            Err(PlanError::Overlap { .. })
        ));
        let c = Edit {
            path: "f".into(),
            start: 4,
            end: 9,
            old: String::new(),
            new: String::new(),
        };
        assert!(matches!(
            apply(&files("f", text), &[c]),
            Err(PlanError::OutOfRange { .. })
        ));
    }

    #[test]
    fn an_edit_inside_a_character_is_refused() {
        let text = "caf\u{e9} x";
        let bad = Edit {
            path: "f".into(),
            start: 4,
            end: 5,
            old: String::new(),
            new: "e".into(),
        };
        assert!(matches!(
            apply(&files("f", text), &[bad]),
            Err(PlanError::NotOnBoundary { .. })
        ));
    }

    #[test]
    fn an_unknown_file_is_refused() {
        let e = Edit {
            path: "nope".into(),
            start: 0,
            end: 0,
            old: String::new(),
            new: "x".into(),
        };
        assert!(matches!(
            apply(&BTreeMap::new(), &[e]),
            Err(PlanError::UnknownFile(_))
        ));
    }
}

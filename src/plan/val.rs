//! A value computed in a pipeline, as SQL over the columns it reads.
//!
//! Each column a value reads is a token in its text, `\u{1}<n>\u{2}`, so that values compose by
//! pasting one value's text into another's (as SQL inlines a CTE) and the build names the columns
//! when it knows which relations they resolve to. A value whose formula is not known keeps the
//! columns it reads and no text.

use std::collections::{HashMap, HashSet};

use super::{Column, ColumnRead, Flow, Table};

const OPEN: char = '\u{1}';
const CLOSE: char = '\u{2}';

/// The columns a flow reads, each once, numbered in the order they were first named.
#[derive(Debug, Default, Clone)]
pub struct Refs {
    items: Vec<ColumnRead>,
    index: HashMap<(usize, String), usize>,
}

impl Refs {
    pub fn intern(&mut self, table: usize, column: &str) -> usize {
        if let Some(&id) = self.index.get(&(table, column.to_string())) {
            return id;
        }
        let id = self.items.len();
        self.items.push(ColumnRead {
            table,
            column: column.to_string(),
        });
        self.index.insert((table, column.to_string()), id);
        id
    }

    pub fn get(&self, id: usize) -> &ColumnRead {
        &self.items[id]
    }
}

/// How much text one value may hold before its formula is dropped and only its reads kept, so a
/// chain of derived columns that each double the last stays bounded.
pub const MAX_TEXT: usize = 16 * 1024;

#[derive(Debug, Clone, Default)]
pub struct Val {
    /// The SQL, with a token for each column; none when the formula is not known.
    pub text: Option<String>,
    /// The columns it reads, by `Refs` id.
    pub reads: Vec<usize>,
    /// Whether the text needs no brackets inside a larger expression.
    pub atom: bool,
    /// Whether it is known to be a string, so `+` means concatenation.
    pub string: bool,
    /// The column it is, unchanged.
    pub direct: Option<usize>,
    /// Whether it aggregates rows.
    pub aggregate: bool,
    /// Whether its formula was dropped for being too long, so the column can say so.
    pub oversized: bool,
}

impl Val {
    pub fn read(id: usize, string: bool) -> Val {
        Val {
            text: Some(format!("{OPEN}{id}{CLOSE}")),
            reads: vec![id],
            atom: true,
            string,
            direct: Some(id),
            ..Val::default()
        }
    }

    /// A literal of the pipeline's own text. A text that holds the token characters would pass
    /// for a column read, so such a literal is a value of no known formula.
    pub fn literal(text: impl Into<String>, string: bool) -> Val {
        let text = text.into();
        if has_marker(&text) {
            return Val {
                atom: true,
                string,
                ..Val::default()
            };
        }
        Val {
            text: Some(text),
            atom: true,
            string,
            ..Val::default()
        }
    }

    pub fn string(value: &str) -> Val {
        Val::literal(format!("'{}'", value.replace('\'', "''")), true)
    }

    /// A value of unknown formula that reads `reads`.
    pub fn unknown(reads: Vec<usize>) -> Val {
        Val {
            reads,
            atom: true,
            ..Val::default()
        }
    }

    /// The text for use inside a larger expression.
    pub fn wrapped(&self) -> Option<String> {
        self.text.as_ref().map(|t| {
            if self.atom {
                t.clone()
            } else {
                format!("({t})")
            }
        })
    }

    /// `NAME(args)` of values.
    pub fn call(name: &str, args: &[Val]) -> Val {
        let texts: Option<Vec<&str>> = args.iter().map(|a| a.text.as_deref()).collect();
        let text = texts.map(|t| format!("{name}({})", t.join(", ")));
        Val::combine(text, args, true)
    }

    /// `left op right`.
    pub fn binary(left: &Val, op: &str, right: &Val) -> Val {
        let text = match (left.wrapped(), right.wrapped()) {
            (Some(l), Some(r)) => Some(format!("{l} {op} {r}")),
            _ => None,
        };
        Val::combine(text, &[left.clone(), right.clone()], false)
    }

    /// A formula over `args`: reads are theirs together.
    pub fn combine(text: Option<String>, args: &[Val], atom: bool) -> Val {
        let mut reads: Vec<usize> = Vec::new();
        let mut seen: HashSet<usize> = HashSet::new();
        for arg in args {
            for &r in &arg.reads {
                if seen.insert(r) {
                    reads.push(r);
                }
            }
        }
        let long = text.as_ref().is_some_and(|t| t.len() > MAX_TEXT);
        let text = text.filter(|t| t.len() <= MAX_TEXT);
        Val {
            text,
            reads,
            atom,
            string: false,
            direct: None,
            aggregate: args.iter().any(|a| a.aggregate),
            oversized: long || args.iter().any(|a| a.oversized),
        }
    }

    /// This value, reading what `args` read too.
    pub fn with_reads_of(mut self, args: &[Val]) -> Val {
        for arg in args {
            for &r in &arg.reads {
                if !self.reads.contains(&r) {
                    self.reads.push(r);
                }
            }
        }
        self
    }

    pub fn with_string(mut self, string: bool) -> Val {
        self.string = string;
        self
    }

    /// The column this value is, for the plan.
    pub fn column(&self, name: &str, refs: &Refs) -> Column {
        let mut local: Vec<usize> = Vec::new();
        let mut place: HashMap<usize, usize> = HashMap::new();
        for &r in &self.reads {
            if let std::collections::hash_map::Entry::Vacant(e) = place.entry(r) {
                e.insert(local.len());
                local.push(r);
            }
        }
        let reads = local.iter().map(|&r| refs.get(r).clone()).collect();
        if let Some(id) = self.direct
            && self.reads == [id]
        {
            return Column {
                name: name.to_string(),
                reads,
                expression: None,
                transform: "direct",
            };
        }
        // A formula with a token that names no column it reads is not a formula: it is dropped.
        let expression = self.text.as_ref().and_then(|text| renumber(text, &place));
        Column {
            name: name.to_string(),
            reads,
            expression,
            transform: "transformed",
        }
    }
}

fn has_marker(text: &str) -> bool {
    text.contains(OPEN) || text.contains(CLOSE)
}

/// `text` with each token's id replaced by its place in `local`, or none when a token does not
/// name one of them or a token character stands alone.
fn renumber(text: &str, place: &HashMap<usize, usize>) -> Option<String> {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars();
    while let Some(c) = chars.next() {
        if c == CLOSE {
            return None;
        }
        if c != OPEN {
            out.push(c);
            continue;
        }
        let mut digits = String::new();
        let mut closed = false;
        for d in chars.by_ref() {
            if d == CLOSE {
                closed = true;
                break;
            }
            digits.push(d);
        }
        if !closed {
            return None;
        }
        let place = digits
            .parse::<usize>()
            .ok()
            .and_then(|id| place.get(&id).copied())?;
        out.push(OPEN);
        out.push_str(&place.to_string());
        out.push(CLOSE);
    }
    Some(out)
}

/// The flow that writes `columns` to `target`, with the rows decided by `decides`: its columns,
/// and only the tables they and the deciding columns read, numbered from this flow's own.
pub fn finish_flow(
    target: Table,
    columns: &[(String, Val)],
    decides: &[usize],
    refs: &Refs,
    tables: &[Table],
) -> Flow {
    let mut used: Vec<usize> = Vec::new();
    let built: Vec<Column> = columns.iter().map(|(n, v)| v.column(n, refs)).collect();
    let warnings: Vec<String> = columns
        .iter()
        .filter(|(_, v)| v.oversized)
        .map(|(n, _)| {
            format!("column {n}: its formula is too long to keep, only the columns it reads are")
        })
        .collect();
    let mut references: Vec<ColumnRead> = Vec::new();
    let mut seen: HashSet<ColumnRead> = HashSet::new();
    for &id in decides {
        let read = refs.get(id).clone();
        if seen.insert(read.clone()) {
            references.push(read);
        }
    }
    for read in built
        .iter()
        .flat_map(|c| c.reads.iter())
        .chain(references.iter())
    {
        if !used.contains(&read.table) {
            used.push(read.table);
        }
    }
    let local = |t: usize| used.iter().position(|&u| u == t).unwrap_or(0);
    let columns = built
        .into_iter()
        .map(|mut c| {
            c.reads.iter_mut().for_each(|r| r.table = local(r.table));
            c
        })
        .collect();
    for r in &mut references {
        r.table = local(r.table);
    }
    Flow {
        target,
        reads: used.iter().map(|&t| tables[t].clone()).collect(),
        columns,
        auto_map: false,
        references,
        warnings,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_column_passed_on_is_direct_and_has_no_formula() {
        let mut refs = Refs::default();
        let id = refs.intern(0, "id");
        let column = Val::read(id, false).column("order_id", &refs);
        assert_eq!(column.transform, "direct");
        assert_eq!(column.expression, None);
        assert_eq!(
            column.reads,
            vec![ColumnRead {
                table: 0,
                column: "id".into()
            }]
        );
    }

    #[test]
    fn tokens_are_numbered_by_the_columns_the_value_reads() {
        let mut refs = Refs::default();
        let skipped = refs.intern(0, "skipped");
        let price = refs.intern(0, "price");
        let qty = refs.intern(1, "qty");
        assert_eq!((skipped, price, qty), (0, 1, 2));
        let total = Val::binary(&Val::read(price, false), "*", &Val::read(qty, false));
        let column = total.column("total", &refs);
        assert_eq!(
            column.expression.as_deref(),
            Some("\u{1}0\u{2} * \u{1}1\u{2}")
        );
        assert_eq!(column.reads.len(), 2);
        assert_eq!(column.reads[1].table, 1);
    }

    #[test]
    fn a_formula_that_is_not_known_keeps_what_it_reads() {
        let mut refs = Refs::default();
        let a = refs.intern(0, "a");
        let value = Val::call("F", &[Val::read(a, false), Val::unknown(vec![])]);
        assert!(value.text.is_none());
        let column = value.column("x", &refs);
        assert_eq!(column.expression, None);
        assert_eq!(column.reads.len(), 1);
    }
}

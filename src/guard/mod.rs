//! The answer guard: every number in an answer traced to a value Konstruct computed.
//!
//! `konstruct ask` gives a model results by id (`r1`, `r2`), each the output of a query Konstruct
//! checked and ran, and the model writes its answer with references to them (`{{r1.revenue}}`,
//! `{{(r1.revenue - r2.revenue) / r2.revenue | percent}}`) in place of numbers. [`check`] reads
//! such an answer: it evaluates each reference over the computed values, writes the result in the
//! format asked for, and scans the rest of the text for numbers. A number left in the prose is
//! refused unless it names a time or a thing rather than a quantity (a date, a year, a time, an
//! ordinal, a list marker, an identifier, a version) or is quoted from the question; each refusal
//! says which result, or which difference or ratio of two values of one column, it would have
//! been, so the model can write the reference instead, and otherwise says to compute it.
//!
//! [`trace`] reads a text that cites numbers in the ordinary way, as another agent's answer does,
//! and says of each which computed value backs it at the precision the number is written to. A
//! number that is a difference, sum, ratio or relative change of two values of one column
//! (`r1.revenue[2]` and `r1.revenue[1]`, or `r1.revenue` and `r2.revenue`) is reported as derived,
//! which is weaker: two values of one column combined are still a choice of which two. Values of
//! different columns are never combined, and a plain number is never matched to a relative change
//! nor a percentage to a difference, so a number made up is not dressed in an expression.
//!
//! A value that is a constant of the query rather than a value read from the data (Python decides
//! which, from the query's lineage, in `src/answers/`) is named to [`check_with`] and
//! [`trace_with`]: a reference to it is refused unless the question states it, and a number it
//! matches is reported as a constant, not as backed.
//!
//! What it guarantees is about numbers, not reasoning: each number shown is one Konstruct computed
//! or recomputed. Whether the prose around it draws the right conclusion is not checked, and a
//! quantity written in words below eleven (`two thirds`, `doubled`) is not read.

pub mod refs;
pub mod scan;

#[cfg(feature = "python")]
pub mod python;

#[cfg(test)]
mod tests;

use std::collections::{HashMap, HashSet};

pub use refs::{Format, Reference};
pub use scan::{Excluded, Kind, PLACEHOLDER, Token};

/// The longest text the guard reads, in characters.
pub const MAX_TEXT: usize = 1_000_000;
/// The longest question read for the numbers it states, in characters.
pub const MAX_QUESTION: usize = 4_000;
/// The most references one answer may hold.
pub const MAX_REFERENCES: usize = 2_000;
/// The most distinct values a text is traced to; the rest are not read.
pub const MAX_VALUES: usize = 100_000;
/// The most values whose pairs [`trace`] and the hints of [`check`] try as a difference, sum or
/// ratio: the pairs grow as the square of the values.
pub const MAX_PAIR_VALUES: usize = 256;

/// A reference rendered into the answer.
#[derive(Clone, Debug, PartialEq)]
pub struct Rendered {
    /// Where its text is in the rendered answer, in characters.
    pub start: usize,
    pub end: usize,
    pub text: String,
    /// The reference as written, between the braces.
    pub source: String,
    /// The expression as read.
    pub expression: String,
    /// The values it read.
    pub keys: Vec<String>,
    pub value: f64,
}

/// A number the guard would not let through, with why.
#[derive(Clone, Debug, PartialEq)]
pub struct Refusal {
    /// Where it is in the answer as written, in characters.
    pub start: usize,
    pub end: usize,
    pub text: String,
    pub reason: String,
    /// The reference that would give it, when a computed value matches it.
    pub hint: Option<String>,
}

/// An answer read by [`check`].
#[derive(Clone, Debug, Default)]
pub struct Checked {
    /// The answer with each reference written as its value.
    pub rendered: String,
    pub references: Vec<Rendered>,
    pub refused: Vec<Refusal>,
    /// Tokens that look like numbers and state no quantity, and why.
    pub excluded: Vec<Token>,
    /// Numbers quoted from the question.
    pub quoted: Vec<Token>,
}

impl Checked {
    /// Whether every number traced: nothing was refused.
    pub fn passed(&self) -> bool {
        self.refused.is_empty()
    }
}

/// How a number in a text relates to the computed values.
#[derive(Clone, Debug, PartialEq)]
pub enum Status {
    /// It is one of them, at the precision it is written to.
    Backed { key: String, value: f64 },
    /// It is a difference, sum, ratio or relative change of two values of one column: weaker
    /// than backed.
    Derived {
        expression: String,
        keys: Vec<String>,
        value: f64,
    },
    /// It is a constant written in a query, not a value read from the data.
    Constant { key: String, value: f64 },
    /// It is written in the question.
    Quoted,
    /// Nothing computed gives it.
    Unbacked,
}

/// A number of a text and what backs it.
#[derive(Clone, Debug, PartialEq)]
pub struct Claim {
    pub token: Token,
    pub status: Status,
    /// Whether it matches only with its sign turned (a fall written `fell by 12%`).
    pub magnitude: bool,
}

/// Whether `value` rounds to what `token` says, at the precision it is written to: as it is, or
/// as a percentage of a fraction for a percent. Returns whether only its magnitude matched.
pub fn matches(token: &Token, value: f64) -> Option<bool> {
    let scales: &[f64] = match token.kind {
        Kind::Percent | Kind::Points => &[100.0, 1.0],
        Kind::Plain | Kind::Multiple => &[1.0],
    };
    fits(token, value, scales)
}

/// Whether `value` times one of `scales` rounds to what `token` says; with whether only its
/// magnitude did.
fn fits(token: &Token, value: f64, scales: &[f64]) -> Option<bool> {
    if !value.is_finite() || !token.value.is_finite() {
        return None;
    }
    for &scale in scales {
        let candidate = value * scale;
        let tolerance = token.half_step + 1e-9 * candidate.abs().max(1.0);
        if (candidate - token.value).abs() <= tolerance {
            return Some(false);
        }
        if (candidate + token.value).abs() <= tolerance {
            return Some(true);
        }
    }
    None
}

/// How an entry of an [`Index`] is made from the values.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Op {
    /// The value itself.
    Value,
    Minus,
    Plus,
    Ratio,
    Change,
}

impl Op {
    /// The scales a number of `kind` may match an entry made so at: a plain number is a value, a
    /// difference, a sum or a ratio, never a relative change; a percentage is a value or a ratio
    /// or relative change written as a percentage, never a difference; a multiple is a value or a
    /// ratio. A hint names a value only as a fraction for a percentage, since `| percent`
    /// multiplies by 100.
    fn scales(self, kind: Kind, hint: bool) -> &'static [f64] {
        match (kind, self) {
            (Kind::Plain, Op::Value | Op::Minus | Op::Plus | Op::Ratio) => &[1.0],
            (Kind::Multiple, Op::Value | Op::Ratio) => &[1.0],
            (Kind::Percent | Kind::Points, Op::Value) if !hint => &[100.0, 1.0],
            (Kind::Percent | Kind::Points, Op::Value | Op::Ratio | Op::Change) => &[100.0],
            _ => &[],
        }
    }
}

/// A value, or two combined, with where it comes from.
#[derive(Clone, Copy, Debug)]
struct Entry {
    value: f64,
    op: Op,
    a: u32,
    b: u32,
}

impl Entry {
    /// The order the guard prefers matches in: a value before two combined, then the values in
    /// the order given, then the difference, sum, ratio and relative change, in that order.
    fn rank(&self) -> (bool, u32, u32, Op) {
        (self.op != Op::Value, self.a, self.b, self.op)
    }
}

/// The column a value's key names, without its result and row: `revenue` for `r1.revenue[2]`
/// and `r2.revenue`; None for a result of one value (`r1`).
fn column(key: &str) -> Option<&str> {
    let (_, rest) = key.split_once('.')?;
    Some(rest.split_once('[').map_or(rest, |(name, _)| name))
}

/// Every computed value once per column, and every difference, sum, ratio and relative change of
/// two values of one column among the first [`MAX_PAIR_VALUES`], sorted by value, so that each
/// number of a text is matched by a binary search rather than by trying every pair.
struct Index<'a> {
    values: &'a [(String, f64)],
    /// The values read, by their index in `values`, with their column's number.
    kept: Vec<(u32, Option<u32>)>,
    direct: Vec<Entry>,
    derived: Option<Vec<Entry>>,
}

impl<'a> Index<'a> {
    fn new(values: &'a [(String, f64)], constants: &HashSet<String>) -> Self {
        let mut columns: HashMap<&str, u32> = HashMap::new();
        let mut seen: HashSet<(u64, Option<u32>)> = HashSet::new();
        let mut kept = Vec::new();
        for (i, (key, value)) in values.iter().enumerate() {
            if kept.len() >= MAX_VALUES {
                break;
            }
            if !value.is_finite() || constants.contains(&key.to_lowercase()) {
                continue;
            }
            let next = columns.len() as u32;
            let column = column(key).map(|name| *columns.entry(name).or_insert(next));
            // Equal values of one column are one entry: the first, which a reference names.
            if seen.insert((value.to_bits(), column)) {
                kept.push((i as u32, column));
            }
        }
        let mut direct: Vec<Entry> = kept
            .iter()
            .map(|&(i, _)| Entry {
                value: values[i as usize].1,
                op: Op::Value,
                a: i,
                b: 0,
            })
            .collect();
        direct.sort_by(|x, y| x.value.total_cmp(&y.value).then(x.a.cmp(&y.a)));
        Self {
            values,
            kept,
            direct,
            derived: None,
        }
    }

    /// The pairs of one column, built when a number first needs them.
    fn derived(&mut self) -> &[Entry] {
        let values = self.values;
        let kept = &self.kept;
        self.derived.get_or_insert_with(|| {
            let tried: Vec<(u32, u32)> = kept
                .iter()
                .filter_map(|&(i, column)| column.map(|c| (i, c)))
                .take(MAX_PAIR_VALUES)
                .collect();
            let mut found = Vec::new();
            for &(i, column_i) in &tried {
                for &(j, column_j) in &tried {
                    if i == j || column_i != column_j {
                        continue;
                    }
                    let (a, b) = (values[i as usize].1, values[j as usize].1);
                    let mut push = |value: f64, op: Op| {
                        if value.is_finite() {
                            found.push(Entry {
                                value,
                                op,
                                a: i,
                                b: j,
                            });
                        }
                    };
                    push(a - b, Op::Minus);
                    if i < j {
                        push(a + b, Op::Plus);
                    }
                    if b != 0.0 {
                        push(a / b, Op::Ratio);
                        push((a - b) / b, Op::Change);
                    }
                }
            }
            found.sort_by(|x, y| x.value.total_cmp(&y.value));
            found
        })
    }

    /// The best entry of `entries` that `token` matches, with whether only its magnitude did.
    fn best(entries: &[Entry], token: &Token, hint: bool) -> Option<(Entry, bool)> {
        if !token.value.is_finite() {
            return None;
        }
        let mut best: Option<(Entry, bool)> = None;
        for scale in [1.0, 100.0] {
            for target in [token.value / scale, -token.value / scale] {
                // Wider than any tolerance `fits` allows, which then decides.
                let window = token.half_step / scale + 1e-6 * target.abs().max(1.0);
                let low = entries.partition_point(|e| e.value < target - window);
                for entry in entries[low..]
                    .iter()
                    .take_while(|e| e.value <= target + window)
                {
                    let scales = entry.op.scales(token.kind, hint);
                    if !scales.contains(&scale) {
                        continue;
                    }
                    if let Some(magnitude) = fits(token, entry.value, &[scale])
                        && best.is_none_or(|(b, _)| entry.rank() < b.rank())
                    {
                        best = Some((*entry, magnitude));
                    }
                }
            }
        }
        best
    }

    /// What backs `token`: a value, or else two of one column combined.
    fn find(&mut self, token: &Token, hint: bool) -> Option<(Status, bool)> {
        let (entry, magnitude) = match Self::best(&self.direct, token, hint) {
            Some(found) => found,
            None => Self::best(self.derived(), token, hint)?,
        };
        let (a_key, a) = &self.values[entry.a as usize];
        if entry.op == Op::Value {
            let status = Status::Backed {
                key: a_key.clone(),
                value: *a,
            };
            return Some((status, magnitude));
        }
        let b_key = &self.values[entry.b as usize].0;
        let expression = match entry.op {
            Op::Minus => format!("{a_key} - {b_key}"),
            Op::Plus => format!("{a_key} + {b_key}"),
            Op::Ratio => format!("{a_key} / {b_key}"),
            _ => format!("({a_key} - {b_key}) / {b_key}"),
        };
        let status = Status::Derived {
            expression,
            keys: vec![a_key.clone(), b_key.clone()],
            value: entry.value,
        };
        Some((status, magnitude))
    }
}

/// The numbers a question states, read once, so each number of an answer is looked up in it by
/// its kind and value rather than compared with every number of the question.
struct Asked {
    tokens: Vec<Token>,
    exact: HashSet<(Kind, u64)>,
}

impl Asked {
    fn new(question: &str) -> Result<Self, String> {
        if question.chars().count() > MAX_QUESTION {
            return Err(format!(
                "the question is longer than {MAX_QUESTION} characters"
            ));
        }
        let tokens: Vec<Token> = scan::scan(question)
            .into_iter()
            .filter(|t| t.excluded.is_none() && t.value.is_finite())
            .collect();
        let exact = tokens.iter().map(|t| (t.kind, t.value.to_bits())).collect();
        Ok(Self { tokens, exact })
    }

    /// Whether `token` is written in the question, as the same kind of number with the same value.
    fn quotes(&self, token: &Token) -> bool {
        token.value.is_finite() && self.exact.contains(&(token.kind, token.value.to_bits()))
    }

    /// Whether the question states `value`, at the precision it writes it to.
    fn states(&self, value: f64) -> bool {
        self.tokens.iter().any(|t| matches(t, value).is_some())
    }
}

fn lowered(constants: &[String]) -> HashSet<String> {
    constants.iter().map(|k| k.to_lowercase()).collect()
}

/// What backs each number of `text`: a computed value, a difference, sum, ratio or relative
/// change of two values of one column, the question, or nothing. Tokens that state no quantity
/// are left out.
pub fn trace(text: &str, question: &str, values: &[(String, f64)]) -> Result<Vec<Claim>, String> {
    trace_with(text, question, values, &[])
}

/// [`trace`], with the keys of `values` that are constants of their query: a number they match is
/// [`Status::Constant`].
pub fn trace_with(
    text: &str,
    question: &str,
    values: &[(String, f64)],
    constants: &[String],
) -> Result<Vec<Claim>, String> {
    if text.chars().count() > MAX_TEXT {
        return Err(format!("the text is longer than {MAX_TEXT} characters"));
    }
    let asked = Asked::new(question)?;
    let constants = lowered(constants);
    let constant_values: Vec<&(String, f64)> = values
        .iter()
        .filter(|(k, v)| v.is_finite() && constants.contains(&k.to_lowercase()))
        .take(MAX_VALUES)
        .collect();
    let mut index = Index::new(values, &constants);
    Ok(scan::scan(text)
        .into_iter()
        .filter(|t| t.excluded.is_none())
        .map(|token| {
            let (status, magnitude) = if asked.quotes(&token) {
                (Status::Quoted, false)
            } else if let Some(found) = index.find(&token, false) {
                found
            } else if let Some(((key, value), magnitude)) = constant_values
                .iter()
                .find_map(|pair| matches(&token, pair.1).map(|m| (*pair, m)))
            {
                (
                    Status::Constant {
                        key: key.clone(),
                        value: *value,
                    },
                    magnitude,
                )
            } else {
                (Status::Unbacked, false)
            };
            Claim {
                token,
                status,
                magnitude,
            }
        })
        .collect())
}

/// The reference that would give `token`, from the computed values, for a refusal's hint.
fn hint(token: &Token, index: &mut Index<'_>) -> Option<String> {
    let found = index.find(token, true)?;
    let format = match token.kind {
        Kind::Percent | Kind::Points => " | percent",
        _ => "",
    };
    match found.0 {
        Status::Backed { key, .. } => Some(format!("{{{{{key}{format}}}}}")),
        Status::Derived { expression, .. } => Some(format!("{{{{{expression}{format}}}}}")),
        _ => None,
    }
}

/// Reads an answer written with references: renders each, and refuses every number written in
/// the prose that is not quoted from `question`. `values` are the computed values by key
/// (`r1.revenue`, `r1.revenue[2]`, `r1`).
pub fn check(template: &str, question: &str, values: &[(String, f64)]) -> Result<Checked, String> {
    check_with(template, question, values, &[])
}

/// [`check`], with the keys of `values` that are constants of their query: a reference that
/// reads one is refused unless the question states the value it shows.
pub fn check_with(
    template: &str,
    question: &str,
    values: &[(String, f64)],
    constants: &[String],
) -> Result<Checked, String> {
    let chars: Vec<char> = template.chars().collect();
    if chars.len() > MAX_TEXT {
        return Err(format!("the answer is longer than {MAX_TEXT} characters"));
    }
    let asked = Asked::new(question)?;
    let constants = lowered(constants);
    let lookup: HashMap<String, f64> = values.iter().map(|(k, v)| (k.to_lowercase(), *v)).collect();
    let mut checked = Checked::default();
    let mut rendered: Vec<char> = Vec::with_capacity(chars.len());
    let mut masked: Vec<char> = Vec::with_capacity(chars.len());
    // The answer's character each masked character came from.
    let mut origin: Vec<usize> = Vec::with_capacity(chars.len() + 1);
    let mut at = 0;
    while at < chars.len() {
        if chars[at] == '{' && chars.get(at + 1) == Some(&'{') {
            let close = (at + 2..chars.len().saturating_sub(1))
                .find(|&i| chars[i] == '}' && chars[i + 1] == '}');
            let Some(close) = close else {
                checked.refused.push(Refusal {
                    start: at,
                    end: chars.len(),
                    text: chars[at..].iter().take(40).collect(),
                    reason: "a reference opened with {{ is never closed with }}".to_string(),
                    hint: None,
                });
                break;
            };
            let end = close + 2;
            let source: String = chars[at + 2..close].iter().collect();
            let whole: String = chars[at..end].iter().take(200).collect();
            if checked.references.len() >= MAX_REFERENCES {
                return Err(format!(
                    "the answer holds more than {MAX_REFERENCES} references"
                ));
            }
            let mut refuse = |reason: String| {
                checked.refused.push(Refusal {
                    start: at,
                    end,
                    text: whole.clone(),
                    reason,
                    hint: None,
                });
            };
            match render_reference(&source, &lookup) {
                Ok((text, expression, keys, value, format)) => {
                    if let Some(reason) = glued(&chars, at, end, format) {
                        refuse(reason);
                    }
                    if let Some(key) = keys.iter().find(|k| constants.contains(*k))
                        && !asked.states(value)
                    {
                        refuse(format!(
                            "{key} is a constant in the query, not a value read from the data: \
                             a number the query states is the model's own, so compute it from the \
                             data, or leave it out"
                        ));
                    }
                    let start = rendered.len();
                    rendered.extend(text.chars());
                    checked.references.push(Rendered {
                        start,
                        end: rendered.len(),
                        text,
                        source: source.trim().chars().take(MAX_SHOWN).collect(),
                        expression,
                        keys,
                        value,
                    });
                }
                Err(reason) => {
                    refuse(format!(
                        "the reference {whole} cannot be rendered: {reason}"
                    ));
                    rendered.extend(whole.chars());
                }
            }
            masked.push(PLACEHOLDER);
            origin.push(at);
            at = end;
            continue;
        }
        rendered.push(chars[at]);
        masked.push(chars[at]);
        origin.push(at);
        at += 1;
    }
    origin.push(chars.len());
    checked.rendered = rendered.into_iter().collect();
    let masked: String = masked.into_iter().collect();
    let mut index = Index::new(values, &constants);
    for mut token in scan::scan(&masked) {
        token.start = origin[token.start];
        token.end = origin[token.end.min(origin.len() - 1)];
        token.text = chars[token.start..token.end].iter().collect();
        if token.excluded.is_some() {
            checked.excluded.push(token);
        } else if asked.quotes(&token) {
            checked.quoted.push(token);
        } else {
            let hint = hint(&token, &mut index);
            let reason = match &hint {
                Some(found) => format!(
                    "{} is written by hand: write the reference {found}, which Konstruct computes",
                    token.text
                ),
                None => format!(
                    "{} is written by hand and no result Konstruct computed gives it: compute it \
                     with a tool and cite the result, or leave it out",
                    token.text
                ),
            };
            checked.refused.push(Refusal {
                start: token.start,
                end: token.end,
                text: token.text,
                reason,
                hint,
            });
        }
    }
    checked.refused.sort_by_key(|r| r.start);
    Ok(checked)
}

/// The most characters of a reference written back into a receipt.
const MAX_SHOWN: usize = 200;

type RenderedReference = (String, String, Vec<String>, f64, Format);

fn render_reference(
    source: &str,
    lookup: &HashMap<String, f64>,
) -> Result<RenderedReference, String> {
    let reference = refs::parse(source)?;
    let mut keys = Vec::new();
    let value = refs::evaluate(&reference.expr, lookup, &mut keys)?;
    if !value.is_finite() {
        return Err("its value is not a finite number".to_string());
    }
    if let Some(key) = idle(&reference.expr, &keys) {
        return Err(format!(
            "it does not depend on {key}: what it shows is a number chosen by how it is written, \
             not one computed from {key}"
        ));
    }
    Ok((
        refs::render(value, reference.format),
        refs::show(&reference.expr),
        keys,
        value,
        reference.format,
    ))
}

/// A key `expr` names whose value does not change it (`r1 / r1`, `r1 - r1 + r2`), or None. Each
/// key is moved in turn from values that are not the computed ones, so a value that is zero in
/// the data (`r1 * r2` with r2 0) does not make another key look unused.
fn idle(expr: &refs::Expr, keys: &[String]) -> Option<String> {
    let at = |i: usize| ((i as f64) + 2.0).sqrt() * 1.37 + 0.29;
    let base: HashMap<String, f64> = keys
        .iter()
        .enumerate()
        .map(|(i, k)| (k.clone(), at(i)))
        .collect();
    let mut unused = Vec::new();
    let before = refs::evaluate(expr, &base, &mut unused).ok()?;
    if !before.is_finite() {
        return None;
    }
    for (i, key) in keys.iter().enumerate() {
        let mut moved = base.clone();
        moved.insert(key.clone(), at(i) * 1.618 + 0.577);
        let after = refs::evaluate(expr, &moved, &mut unused).ok()?;
        if after.is_finite()
            && (after - before).abs() <= 1e-9 * before.abs().max(after.abs()).max(1.0)
        {
            return Some(key.clone());
        }
    }
    None
}

/// The character before `at`, skipping those that show nothing, and its index.
fn visible_before(chars: &[char], at: usize) -> Option<(usize, char)> {
    (0..at)
        .rev()
        .map(|i| (i, chars[i]))
        .find(|(_, c)| !scan::invisible(*c))
}

/// The character at or after `at`, skipping those that show nothing, and its index.
fn visible_from(chars: &[char], at: usize) -> Option<(usize, char)> {
    (at..chars.len())
        .map(|i| (i, chars[i]))
        .find(|(_, c)| !scan::invisible(*c))
}

/// Why what is written against a reference changes the number a reader takes it to show, or
/// None: a sign or dash before it, digits or another reference touching it, a decimal point
/// before it, letters, a scale or a percent after it.
fn glued(chars: &[char], start: usize, end: usize, format: Format) -> Option<String> {
    let is_word = |c: char| c.is_alphanumeric() || c == '_';
    let numeral = |c: char| c.is_numeric();
    let closes = |i: usize| i > 0 && chars[i] == '}' && chars[i - 1] == '}';
    let opens = |i: usize| chars[i] == '{' && chars.get(i + 1) == Some(&'{');
    if let Some((i, before)) = visible_before(chars, start) {
        let earlier = visible_before(chars, i);
        if before == '-' && !earlier.is_some_and(|(_, c)| is_word(c))
            || scan::dash(before) && before != '-'
        {
            return Some(
                "a minus sign or dash written before a reference reads as its sign: put the sign \
                 inside the reference (-r1.total), or reword"
                    .to_string(),
            );
        }
        if before == ' '
            && let Some((_, dash)) = earlier
            && scan::dash(dash)
            && dash != '-'
        {
            return Some(
                "a dash written before a reference reads as its sign: put the sign inside the \
                 reference (-r1.total), or reword"
                    .to_string(),
            );
        }
        if numeral(before)
            || matches!(before, '.' | ',') && earlier.is_some_and(|(_, c)| numeral(c))
        {
            return Some(
                "digits written straight before a reference change the number it shows".to_string(),
            );
        }
        if before == '.' {
            return Some(
                "a decimal point written before a reference changes the number it shows"
                    .to_string(),
            );
        }
        if closes(i) || matches!(before, '.' | ',') && earlier.is_some_and(|(k, _)| closes(k)) {
            return Some(
                "a reference written against another reads as one number: put words between them"
                    .to_string(),
            );
        }
        if matches!(before, 'x' | 'X') && !earlier.is_some_and(|(_, c)| is_word(c)) {
            return Some("an x written before a reference makes it a multiple: write | number and say what it is".to_string());
        }
    }
    if let Some((i, after)) = visible_from(chars, end) {
        let then = visible_from(chars, i + 1);
        if numeral(after) || matches!(after, '.' | ',') && then.is_some_and(|(_, c)| numeral(c)) {
            return Some(
                "digits written straight after a reference change the number it shows".to_string(),
            );
        }
        if opens(i) || matches!(after, '.' | ',') && then.is_some_and(|(k, _)| opens(k)) {
            return Some(
                "a reference written against another reads as one number: put words between them"
                    .to_string(),
            );
        }
        if after.is_alphabetic() {
            return Some(
                "letters written straight after a reference change what it shows (a scale, an \
                 exponent, a unit): put a space, or use | compact or | percent"
                    .to_string(),
            );
        }
        if after == '%' {
            return Some(percent_reason(format));
        }
    }
    // A word after a space that scales the number or makes it a percentage.
    let from = (end..chars.len())
        .find(|&i| !matches!(chars[i], ' ' | '\u{a0}') && !scan::invisible(chars[i]))
        .unwrap_or(chars.len());
    let mut stop = from;
    while stop < chars.len() && chars[stop].is_alphabetic() {
        stop += 1;
    }
    let word: String = chars[from..stop].iter().collect::<String>().to_lowercase();
    let next: String = {
        let after = (stop..chars.len())
            .find(|&i| chars[i] != ' ')
            .unwrap_or(chars.len());
        let mut e = after;
        while e < chars.len() && chars[e].is_alphabetic() {
            e += 1;
        }
        chars[after..e].iter().collect::<String>().to_lowercase()
    };
    if [
        "hundred", "thousand", "million", "billion", "trillion", "k", "m", "mn", "mm", "b", "bn",
        "t", "tn",
    ]
    .contains(&word.as_str())
    {
        return Some(format!(
            "{word:?} written after a reference scales the number it shows: use | compact"
        ));
    }
    if ["percent", "percentage", "pct", "pp", "bps", "bp"].contains(&word.as_str())
        || (word == "per" && next == "cent")
        || (word == "basis" && next.starts_with("point"))
    {
        return Some(percent_reason(format));
    }
    None
}

fn percent_reason(format: Format) -> String {
    if matches!(format, Format::Percent(_)) {
        "a percent written after a reference already written as a percent doubles it".to_string()
    } else {
        "a percent written after a reference that is not written as one shows the value as if it \
         were a percentage: write {{x | percent}}, which multiplies a fraction by 100"
            .to_string()
    }
}

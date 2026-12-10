//! A PySpark job read as the SQL it runs, without running it.
//!
//! Python is only read: the tree comes from [`crate::pysyntax`] and nothing is imported or
//! evaluated. Each DataFrame is followed as the query that makes it, in a symbolic environment
//! that holds strings, column expressions, DataFrames and the objects that make them (the session,
//! readers and writers, windows). A write (`saveAsTable`, `insertInto`, `writeTo`, `save`, a
//! pipeline's decorated function) becomes one `CREATE TABLE ... AS` or `INSERT INTO` statement
//! whose SELECT is that query, so the lineage of its columns is read by the same analysis as SQL
//! written by hand. What cannot be followed (a name made at run time, a UDF's body) is reported
//! and skipped, never guessed.

use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

use ruff_python_ast::{
    CmpOp, Expr, ExprCall, ExprContext, ExprLambda, FStringPart, InterpolatedStringElement,
    Keyword, Operator, Pattern, Stmt, StmtFunctionDef, UnaryOp,
};

use super::sql::{
    Columns, Slot, ViewError, Views, change_sql, plain_query, temp_view, without_live,
};
use super::{CELL_CALL, Cell, Expectation, Feed, Job, Statement};
use crate::pysyntax::nodes::{call_name, definition_line, dotted, line};
use crate::pysyntax::walk::{Node, walk};
use crate::pysyntax::{Depth, Source, text};

/// How many statements and calls one file may take to read, so a file built to expand cannot
/// take unbounded time (a function that calls two others that each call two more).
const BUDGET: usize = 400_000;
/// How deep user functions are followed into one another.
const INLINE_DEPTH: usize = 24;
/// The longest literal list a loop is unrolled over.
const UNROLL: usize = 64;
/// The longest text, in bytes, a value or a statement is built to; past it the value is unknown.
const MAX_TEXT: usize = 1 << 20;
/// The most items a list the reader builds may hold.
const MAX_LIST: usize = 10_000;
/// How many queries may be nested in one, which sqlglot's analysis recurses over.
const MAX_NESTING: usize = 200;
/// The most SQL text, in bytes, one file may emit.
const MAX_EMITTED: usize = 32 << 20;

/// The names one scope binds. A scope is shared, so a function that closes over it sees the names
/// as they are when it runs.
type Scope<'a> = Rc<RefCell<HashMap<String, Val<'a>>>>;

/// The scopes around a function where it was defined: what it sees besides the module.
type Chain<'a> = Rc<Vec<Scope<'a>>>;

/// A function with the scopes it was defined in and the defaults it was given there.
struct Closure<'a> {
    def: &'a StmtFunctionDef,
    chain: Chain<'a>,
    defaults: Vec<(String, Val<'a>)>,
}

/// A change to a name, so that a branch can be undone and what its arms did read back.
enum Undo<'a> {
    Name(Scope<'a>, String, Option<Val<'a>>),
    View(String, Slot),
}

/// What a branch changed: the names, as scope, name and what each held at the end, and the views.
#[derive(Default)]
struct Touched<'a> {
    names: Vec<(Scope<'a>, String, Option<Val<'a>>)>,
    views: Vec<(String, Slot)>,
}

/// A name changed by some of the ways the code went: its scope, and what each held at the end.
type Changed<'a> = (Scope<'a>, Vec<Option<Val<'a>>>);

fn same_option(a: &Option<Val<'_>>, b: &Option<Val<'_>>) -> bool {
    match (a, b) {
        (None, None) => true,
        (Some(x), Some(y)) => same(x, y),
        _ => false,
    }
}

fn same_slot(a: &Slot, b: &Slot) -> bool {
    match (a, b) {
        (None, None) | (Some(None), Some(None)) => true,
        (Some(Some(x)), Some(Some(y))) => x.id() == y.id(),
        _ => false,
    }
}

/// How a loop's body ended when it did not fall through.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Jump {
    Continue,
    Break,
}

/// What the code after a statement can know of how it ended: the value it returned, if any, and
/// whether it surely did (so nothing after it runs).
#[derive(Clone, Default)]
struct Flow<'a> {
    ret: Option<Val<'a>>,
    definite: bool,
    /// Set where `definite` is because of `break` or `continue`, not a return or a raise.
    jump: Option<Jump>,
}

fn def_key(def: &StmtFunctionDef) -> usize {
    usize::from(def.range.start())
}

/// Whether two values are surely the same one, so that arms which agree keep it.
fn same(a: &Val<'_>, b: &Val<'_>) -> bool {
    match (a, b) {
        (Val::None, Val::None) | (Val::Session, Val::Session) => true,
        (Val::Bool(x), Val::Bool(y)) => x == y,
        (Val::Num(x), Val::Num(y)) | (Val::Str(x), Val::Str(y)) | (Val::Col(x), Val::Col(y)) => {
            x == y
        }
        (Val::Udf(x), Val::Udf(y)) | (Val::Builtin(x), Val::Builtin(y)) => x == y,
        (Val::Frame(x), Val::Frame(y)) => Rc::ptr_eq(x, y) || x.same_as(y),
        (Val::Function(x), Val::Function(y)) => def_key(x.def) == def_key(y.def),
        (Val::Module(x), Val::Module(y)) => x == y,
        (Val::List(x), Val::List(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(p, q)| same(p, q))
        }
        _ => false,
    }
}

/// Two statements one after the other: the later return wins only if it is the one that ends it.
fn join_flows<'a>(first: Flow<'a>, next: Flow<'a>) -> Flow<'a> {
    let ret = match (first.ret, next.ret) {
        (Some(a), Some(b)) if same(&a, &b) => Some(a),
        (Some(_), Some(_)) => Some(Val::Unknown),
        (a, None) => a,
        (None, b) => b,
    };
    Flow {
        ret,
        definite: first.definite || next.definite,
        jump: if first.definite {
            first.jump
        } else {
            next.jump
        },
    }
}

/// Flows that are alternatives: a return that not every one makes, or that differs, is unknown.
fn combine_flows<'a>(flows: Vec<Flow<'a>>) -> Flow<'a> {
    let definite = !flows.is_empty() && flows.iter().all(|f| f.definite);
    let mut ret: Option<Val<'a>> = None;
    let mut partial = false;
    for flow in &flows {
        match &flow.ret {
            Some(value) => {
                ret = Some(match ret {
                    Some(existing) if same(&existing, value) => existing,
                    Some(_) => Val::Unknown,
                    None => value.clone(),
                });
                partial |= !flow.definite;
            }
            None => partial = true,
        }
    }
    if partial && ret.is_some() {
        ret = Some(Val::Unknown);
    }
    Flow {
        ret,
        definite,
        jump: jump_of(&flows),
    }
}

/// The jump every definite flow among `flows` makes, if they agree.
fn jump_of(flows: &[Flow<'_>]) -> Option<Jump> {
    let mut found: Option<Jump> = None;
    for flow in flows.iter().filter(|f| f.definite) {
        match (found, flow.jump) {
            (_, None) => return None,
            (None, jump) => found = jump,
            (Some(a), Some(b)) if a == b => {}
            _ => return Some(Jump::Break),
        }
    }
    found
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Module {
    Functions,
    Window,
    Pipelines,
    Registry,
}

#[derive(Clone)]
struct Frame {
    /// What follows `FROM`: a table, or subqueries and joins with their aliases.
    from: String,
    filters: Vec<String>,
    cols: Option<Vec<String>>,
    /// The aliases a column can be qualified with in `from`.
    quals: Vec<String>,
    alias: Option<String>,
    label: Option<String>,
    /// Whether the order of its columns is that of the DataFrame it stands for. A column replaced
    /// in a frame whose columns are not known moves to the end here but not in Spark, so what
    /// matches columns by position is not read over it.
    ordered: bool,
    /// How many queries are nested in this one, which the SQL analysis recurses over.
    depth: usize,
    /// Whether `from` is one query in brackets and `AS _t`, which is then the frame's own query.
    wrapped: bool,
    /// The columns this frame added or replaced over the frame it was made from, so that further
    /// ones that do not read them are made in the same select and not one nested in it.
    fold: Option<Rc<Fold>>,
    /// Whether `depth` is the frame's own and not one more than the frame it was made from.
    exact_depth: bool,
}

/// A frame and the `withColumn` calls made over it that one select holds.
#[derive(Clone)]
struct Fold {
    base: Frame,
    pairs: Vec<(String, String)>,
}

impl Frame {
    /// The text with the markers `frame_column` leaves resolved for this frame: a qualifier a join
    /// names stays, this frame's own is dropped, and a column of any other DataFrame is not
    /// followed.
    fn settle(&self, text: &str) -> Option<String> {
        resolve(
            &self.quals,
            &[self.alias.as_deref(), self.label.as_deref()],
            text,
        )
    }

    /// Whether two frames are the same query.
    fn same_as(&self, other: &Frame) -> bool {
        self.from == other.from && self.filters == other.filters && self.cols == other.cols
    }

    fn table(name: &str) -> Self {
        Self::of(name.to_owned())
    }

    fn of(from: String) -> Self {
        Self {
            from,
            filters: Vec::new(),
            cols: None,
            quals: Vec::new(),
            alias: None,
            label: None,
            ordered: true,
            depth: 0,
            wrapped: false,
            fold: None,
            exact_depth: false,
        }
    }

    fn subquery(query: String, cols: Option<Vec<String>>) -> Self {
        let mut frame = Self::of(format!("({query}) AS _t"));
        frame.cols = cols;
        frame.wrapped = true;
        frame
    }

    fn source(&self) -> String {
        if self.filters.is_empty() {
            self.from.clone()
        } else {
            format!("{} WHERE {}", self.from, self.filters.join(" AND "))
        }
    }

    /// The query that makes this frame: its own select where it is one, so that what a frame
    /// selects is read as the select it is and not as the columns of a subquery.
    fn query(&self) -> String {
        match self
            .from
            .strip_prefix('(')
            .and_then(|f| f.strip_suffix(") AS _t"))
        {
            Some(inner) if self.wrapped && self.filters.is_empty() => inner.to_owned(),
            _ => format!("SELECT * FROM {}", self.source()),
        }
    }

    /// The text that stands for this frame in a join, and the qualifier its columns have there.
    fn side(&self, fallback: &str, taken: &[String]) -> (String, String) {
        if let Some(alias) = &self.alias
            && self.filters.is_empty()
        {
            return (self.from.clone(), alias.clone());
        }
        let mut qualifier = self
            .alias
            .clone()
            .or_else(|| self.label.clone())
            .unwrap_or_else(|| fallback.to_owned());
        if taken.contains(&qualifier) {
            qualifier = fallback.to_owned();
        }
        (
            format!("({}) AS {}", self.query(), qualifier_sql(&qualifier)),
            qualifier,
        )
    }
}

#[derive(Clone)]
struct Group {
    frame: Frame,
    keys: Vec<String>,
    /// The keys as selected, with the alias a key was given.
    named: Vec<String>,
    kind: &'static str,
}

#[derive(Clone, Default)]
struct Writer {
    frame: Option<Frame>,
    mode: String,
    /// `writeTo`'s table.
    /// The table of `writeTo`.
    table: Option<String>,
}

/// A Delta table, or a merge into one: the table, and the DataFrame it merges.
#[derive(Clone)]
struct Delta {
    target: String,
    source: Option<Frame>,
}

#[derive(Clone, Default)]
struct Case {
    branches: Vec<(String, String)>,
    other: Option<String>,
}

#[derive(Clone, Default)]
struct Window {
    partition: Vec<String>,
    order: Vec<String>,
    frame: Option<String>,
}

#[derive(Clone)]
enum Val<'a> {
    Unknown,
    None,
    Bool(bool),
    Num(String),
    Str(String),
    List(Vec<Val<'a>>),
    Dict(Vec<(String, Val<'a>)>),
    Frame(Rc<Frame>),
    Group(Rc<Group>),
    Writer(Rc<Writer>),
    Reader(Rc<Option<String>>),
    Session,
    Module(Module),
    Col(String),
    Named(String, String),
    Case(Rc<Case>),
    Window(Rc<Window>),
    Function(Rc<Closure<'a>>),
    Lambda(&'a ExprLambda, Chain<'a>),
    Udf(String),
    Builtin(String),
    Delta(Rc<Delta>),
}

struct Args<'a> {
    pos: Vec<Val<'a>>,
    kw: Vec<(String, Val<'a>)>,
}

impl<'a> Args<'a> {
    fn get(&self, index: usize, name: &str) -> Option<&Val<'a>> {
        self.pos
            .get(index)
            .or_else(|| self.kw.iter().find(|(k, _)| k == name).map(|(_, v)| v))
    }

    fn string(&self, index: usize, name: &str) -> Option<String> {
        match self.get(index, name) {
            Some(Val::Str(s)) => Some(s.clone()),
            _ => None,
        }
    }
}

pub struct Interp<'a> {
    source: &'a Source,
    path: String,
    snowpark: bool,
    job: Job,
    globals: Scope<'a>,
    locals: Vec<Scope<'a>>,
    /// Every scope a function closed over, so that they can be emptied at the end: a function is
    /// held by the scope it is defined in, which is a cycle.
    captured: Vec<Scope<'a>>,
    captured_ids: HashSet<usize>,
    /// What was changed since a branch began, newest last, while one is being read.
    journal: Vec<Undo<'a>>,
    recording: usize,
    /// Names the file declares `global` or `nonlocal`: what they hold is not followed.
    declared: HashSet<String>,
    /// Names the file changes in place (`d[k] = v`, `l.append(x)`): a list or a dict under such a
    /// name is not followed.
    mutated: HashSet<String>,
    /// The scopes of comprehensions being read, and whether each is read for every item.
    comps: Vec<(usize, bool)>,
    /// The depth of `locals` of each class body being read.
    in_class: Vec<usize>,
    /// Whether a `break` or `continue` was read in the loop being read.
    jumped: bool,
    cells: Vec<Cell>,
    all_defs: Vec<&'a StmtFunctionDef>,
    pipeline: bool,
    exhausted: bool,
    /// The temporary views this file has made so far, shared by its Python and its SQL cells.
    views: Views,
    counts: HashMap<String, usize>,
    functions: HashMap<String, &'a StmtFunctionDef>,
    ran: HashSet<usize>,
    modules: HashMap<String, Module>,
    builtins: HashMap<String, String>,
    star_import: bool,
    seen: HashSet<(usize, String)>,
    reported: HashSet<String>,
    depth: Depth,
    steps: usize,
    inline: usize,
}

fn is_simple(part: &str) -> bool {
    let mut chars = part.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// A column named by a string, as SQL.
fn column_ref(name: &str) -> String {
    if name == "*" || name.contains('`') {
        return name.to_owned();
    }
    // A name with brackets or operators in it is the name of one column, such as the one an
    // aggregate that was not aliased has (`sum(v)`), not an expression.
    if name
        .chars()
        .any(|c| "()+*/%<>=,'\" ".contains(c) && !name.ends_with(".*"))
    {
        return format!("`{}`", name.replace('`', "``"));
    }
    name.split('.')
        .map(|part| {
            if is_simple(part) || part == "*" {
                part.to_owned()
            } else {
                format!("`{part}`")
            }
        })
        .collect::<Vec<_>>()
        .join(".")
}

fn alias_name(name: &str) -> String {
    if is_simple(name) {
        name.to_owned()
    } else {
        format!("`{}`", name.replace('`', "``"))
    }
}

fn quote(text: &str) -> String {
    let mut out = String::from("'");
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            '\n' => out.push_str("\\n"),
            c => out.push(c),
        }
    }
    out.push('\'');
    out
}

/// The name a plain column or an alias gives a select item.
/// The name Spark gives a column made by an expression that is not aliased: its text, with the
/// names of functions in lower case. `None` where the text is not one this renders as Spark
/// does, so that a name is never guessed.
fn spark_name(sql: &str) -> Option<String> {
    let plain = strip_markers(sql);
    let text = plain.trim();
    if text.is_empty()
        || !text
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || " _(),+-*/%".contains(c))
    {
        return None;
    }
    let mut out = String::with_capacity(text.len());
    let mut word = String::new();
    let flush = |word: &mut String, next: Option<char>, out: &mut String| {
        if next == Some('(') {
            out.push_str(&word.to_ascii_lowercase());
        } else {
            out.push_str(word);
        }
        word.clear();
    };
    for c in text.chars() {
        if c.is_ascii_alphanumeric() || c == '_' {
            word.push(c);
        } else {
            flush(&mut word, Some(c), &mut out);
            out.push(c);
        }
    }
    flush(&mut word, None, &mut out);
    let keywords = [
        "AS", "CASE", "WHEN", "THEN", "ELSE", "END", "CAST", "OVER", "FILTER",
    ];
    if out
        .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
        .any(|w| keywords.iter().any(|k| w.eq_ignore_ascii_case(k)))
    {
        return None;
    }
    // Spark counts rows, not a star.
    Some(out.replace("count(*)", "count(1)"))
}

fn output_name(sql: &str) -> Option<String> {
    let last = sql.rsplit('.').next()?;
    let last = last.trim_matches('`');
    if sql
        .split('.')
        .all(|p| is_simple(p.trim_matches('`')) || p.starts_with('`'))
        && !last.is_empty()
    {
        Some(last.to_owned())
    } else {
        None
    }
}

fn collect_targets(target: &Expr, names: &mut Vec<String>) {
    match target {
        Expr::Name(name) => names.push(name.id.to_string()),
        Expr::Tuple(tuple) => tuple.elts.iter().for_each(|e| collect_targets(e, names)),
        Expr::List(list) => list.elts.iter().for_each(|e| collect_targets(e, names)),
        Expr::Starred(starred) => collect_targets(&starred.value, names),
        _ => {}
    }
}

/// Whether any of the expressions of `later` reads a name `earlier` adds or replaces, or `later`
/// adds one of them again.
fn fold_reads(earlier: &[(String, String)], later: &[(String, String)]) -> bool {
    let names: HashSet<String> = earlier
        .iter()
        .map(|(name, _)| name.to_ascii_lowercase())
        .collect();
    later.iter().any(|(name, expression)| {
        names.contains(&name.to_ascii_lowercase())
            || expression
                .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_'))
                .any(|word| !word.is_empty() && names.contains(&word.to_ascii_lowercase()))
    })
}

/// What a comparison of two values the file settles is, if it is settled: strings are equal or
/// not, and a string is in a list of strings or not.
fn settled(left: &Val<'_>, op: &CmpOp, right: &Val<'_>) -> Option<bool> {
    match (left, op, right) {
        (Val::Str(a), CmpOp::Eq, Val::Str(b)) => Some(a == b),
        (Val::Str(a), CmpOp::NotEq, Val::Str(b)) => Some(a != b),
        (Val::Bool(a), CmpOp::Eq | CmpOp::Is, Val::Bool(b)) => Some(a == b),
        (Val::Bool(a), CmpOp::NotEq | CmpOp::IsNot, Val::Bool(b)) => Some(a != b),
        (Val::None, CmpOp::Is | CmpOp::Eq, Val::None) => Some(true),
        (Val::None, CmpOp::IsNot | CmpOp::NotEq, Val::None) => Some(false),
        (Val::Str(a), CmpOp::In | CmpOp::NotIn, Val::List(items)) => {
            let strings: Option<Vec<&String>> = items
                .iter()
                .map(|v| match v {
                    Val::Str(s) => Some(s),
                    _ => None,
                })
                .collect();
            let found = strings?.contains(&a);
            Some(found == matches!(op, CmpOp::In))
        }
        _ => None,
    }
}

/// The name an expression is a part of: `d` for `d`, `d['k']` and `d.a.b`.
fn root_name(expr: &Expr) -> Option<&str> {
    match expr {
        Expr::Name(name) => Some(name.id.as_str()),
        Expr::Subscript(subscript) => root_name(&subscript.value),
        Expr::Attribute(attribute) => root_name(&attribute.value),
        Expr::Starred(starred) => root_name(&starred.value),
        Expr::Call(call) => match &*call.func {
            Expr::Attribute(attribute) => root_name(&attribute.value),
            _ => None,
        },
        _ => None,
    }
}

/// The names the file changes in place: a name assigned through (`d[k] = v`, `o.a = v`, `del
/// d[k]`), named as the object of a method that changes it (`l.append(x)`), passed to a function
/// that does either to its parameter, or sharing its value with one that is.
/// A call of a function by name: the function, the names its positional arguments are parts of,
/// and its keyword arguments.
type Call = (String, Vec<Option<String>>, Vec<(String, String)>);

fn mutated_names(body: &[Stmt]) -> HashSet<String> {
    const MUTATORS: &[&str] = &[
        "update",
        "append",
        "extend",
        "insert",
        "pop",
        "popitem",
        "remove",
        "clear",
        "setdefault",
        "sort",
        "reverse",
        "add",
        "discard",
        "__setitem__",
        "__delitem__",
    ];
    let mut mutated: HashSet<String> = HashSet::new();
    let mut links: Vec<(String, String)> = Vec::new();
    let mut calls: Vec<Call> = Vec::new();
    let mut defs: Vec<(String, Vec<String>)> = Vec::new();
    walk(body.iter().map(Node::Stmt), |node| match node {
        Node::Expr(Expr::Subscript(subscript))
            if matches!(subscript.ctx, ExprContext::Store | ExprContext::Del) =>
        {
            if let Some(root) = root_name(&subscript.value) {
                mutated.insert(root.to_owned());
            }
        }
        Node::Expr(Expr::Attribute(attribute))
            if matches!(attribute.ctx, ExprContext::Store | ExprContext::Del) =>
        {
            if let Some(root) = root_name(&attribute.value) {
                mutated.insert(root.to_owned());
            }
        }
        Node::Expr(Expr::Call(call)) => match &*call.func {
            Expr::Attribute(attribute) if MUTATORS.contains(&attribute.attr.as_str()) => {
                if let Some(root) = root_name(&attribute.value) {
                    mutated.insert(root.to_owned());
                }
            }
            Expr::Name(function) => {
                let positional = call
                    .arguments
                    .args
                    .iter()
                    .map(|a| root_name(a).map(str::to_owned))
                    .collect();
                let keywords = call
                    .arguments
                    .keywords
                    .iter()
                    .filter_map(|k| {
                        Some((k.arg.as_ref()?.to_string(), root_name(&k.value)?.to_owned()))
                    })
                    .collect();
                calls.push((function.id.to_string(), positional, keywords));
            }
            _ => {}
        },
        Node::Stmt(Stmt::Assign(assign)) => {
            if let Some(value) = root_name(&assign.value) {
                for target in &assign.targets {
                    let mut names = Vec::new();
                    collect_targets(target, &mut names);
                    links.extend(names.into_iter().map(|n| (n, value.to_owned())));
                }
            }
        }
        Node::Stmt(Stmt::For(statement)) => {
            if let Some(value) = root_name(&statement.iter) {
                let mut names = Vec::new();
                collect_targets(&statement.target, &mut names);
                links.extend(names.into_iter().map(|n| (n, value.to_owned())));
            }
        }
        Node::Stmt(Stmt::FunctionDef(def)) => {
            let params = def
                .parameters
                .iter_non_variadic_params()
                .map(|p| p.parameter.name.to_string())
                .collect();
            defs.push((def.name.to_string(), params));
        }
        _ => {}
    });
    // Until nothing more is found: sharing a value, and passing a name to a function that
    // changes its parameter, both reach further names.
    for _ in 0..16 {
        let before = mutated.len();
        for (a, b) in &links {
            if mutated.contains(a) {
                mutated.insert(b.clone());
            }
            if mutated.contains(b) {
                mutated.insert(a.clone());
            }
        }
        for (function, positional, keywords) in &calls {
            for (_, params) in defs.iter().filter(|(name, _)| name == function) {
                for (index, argument) in positional.iter().enumerate() {
                    if let (Some(argument), Some(param)) = (argument, params.get(index))
                        && mutated.contains(param)
                    {
                        mutated.insert(argument.clone());
                    }
                }
                for (param, argument) in keywords {
                    if mutated.contains(param) {
                        mutated.insert(argument.clone());
                    }
                }
            }
        }
        if mutated.len() == before {
            break;
        }
    }
    mutated
}

/// The names a `case` pattern captures.
fn pattern_names(pattern: &Pattern, names: &mut Vec<String>) {
    match pattern {
        Pattern::MatchAs(m) => {
            if let Some(name) = &m.name {
                names.push(name.to_string());
            }
            if let Some(inner) = &m.pattern {
                pattern_names(inner, names);
            }
        }
        Pattern::MatchStar(m) => {
            if let Some(name) = &m.name {
                names.push(name.to_string());
            }
        }
        Pattern::MatchMapping(m) => {
            if let Some(rest) = &m.rest {
                names.push(rest.to_string());
            }
            m.patterns.iter().for_each(|p| pattern_names(p, names));
        }
        Pattern::MatchSequence(m) => m.patterns.iter().for_each(|p| pattern_names(p, names)),
        Pattern::MatchOr(m) => m.patterns.iter().for_each(|p| pattern_names(p, names)),
        Pattern::MatchClass(m) => {
            m.arguments
                .patterns
                .iter()
                .for_each(|p| pattern_names(p, names));
            m.arguments
                .keywords
                .iter()
                .for_each(|k| pattern_names(&k.pattern, names));
        }
        Pattern::MatchValue(_) | Pattern::MatchSingleton(_) => {}
    }
}

/// How many bytes a value holds, to keep what the reader builds from growing without bound.
fn weight(value: &Val<'_>) -> usize {
    match value {
        Val::Str(s) | Val::Num(s) | Val::Col(s) | Val::Udf(s) | Val::Builtin(s) => s.len(),
        Val::Named(a, b) => a.len() + b.len(),
        Val::Frame(f) => f.from.len() + f.filters.iter().map(String::len).sum::<usize>() + 64,
        Val::Group(g) => weight(&Val::Frame(Rc::new(g.frame.clone()))),
        Val::Case(c) => c
            .branches
            .iter()
            .map(|(a, b)| a.len() + b.len())
            .sum::<usize>(),
        Val::List(items) => items.iter().map(|v| weight(v) + 16).sum(),
        Val::Dict(items) => items.iter().map(|(k, v)| k.len() + weight(v) + 16).sum(),
        _ => 0,
    }
}

fn list_len(value: &Val<'_>) -> usize {
    match value {
        Val::List(items) => items.len(),
        Val::Dict(items) => items.len(),
        _ => 0,
    }
}

/// A qualifier as SQL: a word SQL keeps for itself is quoted, as a variable named `left` or
/// `order` is a fair name for a DataFrame.
fn qualifier_sql(name: &str) -> String {
    const RESERVED: &[&str] = &[
        "all",
        "and",
        "any",
        "as",
        "asc",
        "between",
        "by",
        "case",
        "cross",
        "desc",
        "distinct",
        "else",
        "end",
        "except",
        "exists",
        "false",
        "from",
        "full",
        "group",
        "having",
        "in",
        "inner",
        "intersect",
        "into",
        "is",
        "join",
        "left",
        "like",
        "limit",
        "natural",
        "not",
        "null",
        "on",
        "or",
        "order",
        "outer",
        "over",
        "right",
        "select",
        "table",
        "then",
        "true",
        "union",
        "using",
        "values",
        "when",
        "where",
        "window",
        "with",
        "offset",
        "partition",
        "lateral",
        "semi",
        "anti",
    ];
    if RESERVED.contains(&name.to_ascii_lowercase().as_str()) {
        format!("`{name}`")
    } else {
        name.to_owned()
    }
}

/// A column name that is only a name: no qualifier, call or operator.
fn is_plain(text: &str) -> bool {
    is_simple(text) || (text.starts_with('`') && text.ends_with('`') && text.len() > 2)
}

/// A table name safe to put in a statement: dotted parts, each plain or quoted with backticks.
fn valid_table(name: &str) -> bool {
    !name.is_empty()
        && !name
            .chars()
            .any(|c| c.is_whitespace() || "();'\"".contains(c))
        && !name.contains("--")
}

fn type_sql(class: &str) -> Option<&'static str> {
    Some(match class {
        "StringType" => "STRING",
        "IntegerType" => "INT",
        "LongType" => "BIGINT",
        "ShortType" => "SMALLINT",
        "ByteType" => "TINYINT",
        "DoubleType" => "DOUBLE",
        "FloatType" => "FLOAT",
        "BooleanType" => "BOOLEAN",
        "DateType" => "DATE",
        "TimestampType" => "TIMESTAMP",
        "TimestampNTZType" => "TIMESTAMP_NTZ",
        "BinaryType" => "BINARY",
        "DecimalType" => "DECIMAL",
        _ => return None,
    })
}

/// The positions of a function's arguments that are literals where a string is given, which
/// otherwise names a column.
fn literal_positions(name: &str) -> &'static [usize] {
    match name {
        "concat_ws" | "format_string" | "date_trunc" | "locate" => &[0],
        "date_format" | "to_date" | "to_timestamp" | "split" | "regexp_extract"
        | "array_contains" | "trunc" | "from_unixtime" | "get_json_object" | "from_json"
        | "unix_timestamp" | "from_utc_timestamp" | "to_utc_timestamp" | "next_day"
        | "regexp_like" | "instr" | "like" | "ilike" | "rlike" | "to_char" | "to_number" => &[1],
        "regexp_replace" | "translate" | "replace" | "regexp_extract_all" => &[1, 2],
        "lpad" | "rpad" => &[2],
        "lit" | "expr" => &[0],
        _ => &[],
    }
}

impl<'a> Interp<'a> {
    pub fn new(source: &'a Source, path: &str, snowpark: bool) -> Self {
        Self {
            source,
            path: path.to_owned(),
            snowpark,
            job: Job::default(),
            globals: Scope::default(),
            locals: Vec::new(),
            captured: Vec::new(),
            captured_ids: HashSet::new(),
            journal: Vec::new(),
            recording: 0,
            declared: HashSet::new(),
            mutated: HashSet::new(),
            comps: Vec::new(),
            in_class: Vec::new(),
            jumped: false,
            cells: Vec::new(),
            all_defs: Vec::new(),
            pipeline: false,
            exhausted: false,
            views: Views::default(),
            counts: HashMap::new(),
            functions: HashMap::new(),
            ran: HashSet::new(),
            modules: HashMap::new(),
            builtins: HashMap::new(),
            star_import: false,
            seen: HashSet::new(),
            reported: HashSet::new(),
            depth: Depth::default(),
            steps: 0,
            inline: 0,
        }
    }

    pub fn set_cells(&mut self, cells: Vec<Cell>) {
        self.cells = cells;
    }

    pub fn finish(self) -> Job {
        // A function and the scope it is defined in hold one another.
        for scope in &self.captured {
            scope.borrow_mut().clear();
        }
        self.globals.borrow_mut().clear();
        let mut job = self.job;
        job.steps += self.steps;
        job
    }

    fn problem(&mut self, at: usize, message: &str) {
        let text = format!("{}:{at}: {message}", self.path);
        if self.reported.insert(text.clone()) {
            self.job.problems.push(text);
        }
    }

    fn emit(&mut self, at: usize, sql: String) {
        self.emit_as(at, sql, false);
    }

    /// Emits a statement; `table_only` where only its tables are known, not its columns.
    fn emit_as(&mut self, at: usize, sql: String, table_only: bool) {
        let sql = strip_markers(&sql);
        if sql.len() > MAX_TEXT {
            self.problem(at, "a statement too large to read");
            return;
        }
        // The views it reads are put in front of it, once each.
        let sql = match self.views.apply(&sql) {
            Ok(sql) => sql,
            Err(ViewError::Unknown(name)) => {
                self.problem(
                    at,
                    &format!(
                        "the temporary view {name} read here is not known at this point, so the statement is not read"
                    ),
                );
                return;
            }
            Err(ViewError::TooLarge) => {
                self.problem(at, "a statement too large to read");
                return;
            }
        };
        if self.job.emitted + sql.len() > MAX_EMITTED {
            self.problem(at, "a statement too large to read");
            return;
        }
        self.steps += sql.len() / 1024;
        if self.seen.insert((at, sql.clone())) {
            self.job.emitted += sql.len();
            self.job.statements.push(Statement {
                line: at,
                sql,
                table_only,
            });
        }
    }

    // The file as a whole

    pub fn run(&mut self, body: &'a [Stmt]) {
        self.prepare(body);
        self.exec_body(body);
        // A function nobody called is read as it stands, with what it is given unknown, so a job
        // that only defines its steps is still read.
        let idle: Vec<&'a StmtFunctionDef> = self
            .all_defs
            .iter()
            .copied()
            .filter(|def| !self.ran.contains(&def_key(def)))
            .collect();
        for def in idle {
            if !self.ran.contains(&def_key(def)) {
                self.run_alone(def);
            }
        }
        if self.depth.exceeded() {
            let message = "not valid Python: expressions are nested too deeply";
            self.job
                .problems
                .push(format!("{}:1: {message}", self.path));
        }
        self.job.statements.sort_by_key(|s| s.line);
        self.job.problems.sort_by_key(|p| {
            p.split(':')
                .nth(1)
                .and_then(|n| n.parse::<usize>().ok())
                .unwrap_or(0)
        });
    }

    /// What the whole file binds, what it imports and the functions it defines, so that a name is
    /// known wherever it is used.
    fn prepare(&mut self, body: &'a [Stmt]) {
        let mut counts: HashMap<String, usize> = HashMap::new();
        let mut modules: HashMap<String, Module> = HashMap::new();
        let mut builtins: HashMap<String, String> = HashMap::new();
        let mut star = false;
        let mut declared: HashSet<String> = HashSet::new();
        {
            let mut bind = |name: &str| *counts.entry(name.to_owned()).or_insert(0) += 1;
            walk(body.iter().map(Node::Stmt), |node| match node {
                Node::Expr(Expr::Name(name))
                    if matches!(name.ctx, ExprContext::Store | ExprContext::Del) =>
                {
                    bind(name.id.as_str());
                }
                Node::Arg(parameter) => bind(parameter.name.as_str()),
                Node::Stmt(Stmt::Global(global)) => {
                    global.names.iter().for_each(|n| {
                        bind(n.as_str());
                        declared.insert(n.to_string());
                    });
                }
                Node::Stmt(Stmt::Nonlocal(nonlocal)) => {
                    nonlocal.names.iter().for_each(|n| {
                        bind(n.as_str());
                        declared.insert(n.to_string());
                    });
                }
                Node::Stmt(Stmt::FunctionDef(def)) => bind(def.name.as_str()),
                Node::Stmt(Stmt::ClassDef(class)) => bind(class.name.as_str()),
                Node::Alias(alias) => {
                    let name = alias.asname.as_ref().map_or_else(
                        || {
                            alias
                                .name
                                .as_str()
                                .split('.')
                                .next()
                                .unwrap_or_default()
                                .to_owned()
                        },
                        |a| a.as_str().to_owned(),
                    );
                    bind(&name);
                }
                Node::Handler(ruff_python_ast::ExceptHandler::ExceptHandler(handler)) => {
                    if let Some(name) = &handler.name {
                        bind(name.as_str());
                    }
                }
                Node::Pattern(Pattern::MatchAs(m)) => {
                    if let Some(name) = &m.name {
                        bind(name.as_str());
                    }
                }
                Node::Pattern(Pattern::MatchStar(m)) => {
                    if let Some(name) = &m.name {
                        bind(name.as_str());
                    }
                }
                Node::Pattern(Pattern::MatchMapping(m)) => {
                    if let Some(rest) = &m.rest {
                        bind(rest.as_str());
                    }
                }
                _ => {}
            });
        }
        walk(body.iter().map(Node::Stmt), |node| {
            let Node::Stmt(statement) = node else { return };
            match statement {
                Stmt::Import(import) => {
                    for alias in &import.names {
                        let full = alias.name.as_str();
                        let bound = alias
                            .asname
                            .as_ref()
                            .map_or_else(|| full.split('.').next().unwrap_or(full), |a| a.as_str());
                        match full {
                            "dlt" | "pyspark.pipelines" => {
                                modules.insert(bound.to_owned(), Module::Pipelines);
                            }
                            "pyspark.sql.functions" => {
                                modules.insert(bound.to_owned(), Module::Functions);
                            }
                            "pyspark.sql.window" => {
                                modules.insert(bound.to_owned(), Module::Window);
                            }
                            _ => {}
                        }
                    }
                }
                Stmt::ImportFrom(import) => {
                    let module = import.module.as_ref().map_or("", |m| m.as_str());
                    for alias in &import.names {
                        let name = alias.name.as_str();
                        let bound = alias.asname.as_ref().map_or(name, |a| a.as_str());
                        match (module, name) {
                            (_, "*") if module == "pyspark.sql.functions" => star = true,
                            ("pyspark", "pipelines") | ("pyspark.sql", "pipelines") => {
                                modules.insert(bound.to_owned(), Module::Pipelines);
                            }
                            ("pyspark.sql", "functions") => {
                                modules.insert(bound.to_owned(), Module::Functions);
                            }
                            ("pyspark.sql", "Window") | ("pyspark.sql.window", "Window") => {
                                modules.insert(bound.to_owned(), Module::Window);
                            }
                            ("pyspark.sql.functions", _) => {
                                builtins.insert(bound.to_owned(), name.to_owned());
                            }
                            ("delta.tables", "DeltaTable") => {
                                builtins.insert(bound.to_owned(), "DeltaTable".to_owned());
                            }
                            ("dlt", _) | ("pyspark.pipelines", _) => {
                                builtins.insert(bound.to_owned(), format!("dlt.{name}"));
                            }
                            _ => {}
                        }
                    }
                }
                _ => {}
            }
        });
        self.pipeline = modules.values().any(|m| *m == Module::Pipelines)
            || builtins.values().any(|b| b.starts_with("dlt."));
        for (name, module) in [
            ("F", Module::Functions),
            ("Window", Module::Window),
            ("dlt", Module::Pipelines),
        ] {
            modules.entry(name.to_owned()).or_insert(module);
        }
        self.declared = declared;
        self.mutated = mutated_names(body);
        self.counts = counts;
        self.modules = modules;
        self.builtins = builtins;
        self.star_import = star;
        // Hoisted, so a function is known before the line that defines it is reached.
        for statement in body {
            if let Stmt::FunctionDef(def) = statement {
                self.functions.insert(def.name.to_string(), def);
                self.globals.borrow_mut().insert(
                    def.name.to_string(),
                    Val::Function(Rc::new(Closure {
                        def,
                        chain: Rc::default(),
                        defaults: Vec::new(),
                    })),
                );
            }
        }
        let mut defs: Vec<&'a StmtFunctionDef> = Vec::new();
        walk(body.iter().map(Node::Stmt), |node| {
            if let Node::Stmt(Stmt::FunctionDef(def)) = node {
                defs.push(def);
            }
        });
        self.all_defs = defs;
    }

    // Scopes

    fn is_session_name(&self, name: &str) -> bool {
        let lower = name.to_ascii_lowercase();
        if self.snowpark {
            lower.ends_with("spark")
        } else {
            lower.ends_with("spark") || lower.ends_with("session")
        }
    }

    fn lookup(&mut self, name: &str) -> Option<Val<'a>> {
        // What a function rebinds with `global` or `nonlocal` is not known anywhere.
        if self.declared.contains(name) {
            return Some(Val::Unknown);
        }
        let local = self
            .locals
            .iter()
            .rev()
            .find_map(|scope| scope.borrow().get(name).cloned());
        let value = match local {
            Some(value) => value,
            None => {
                let value = self.globals.borrow().get(name)?.clone();
                // What a module binds more than once is not known inside a function.
                if !self.locals.is_empty() && self.counts.get(name) != Some(&1) {
                    return Some(Val::Unknown);
                }
                value
            }
        };
        self.charge(&value);
        // A list or a dict the file changes in place is not what it was made as.
        if matches!(value, Val::List(_) | Val::Dict(_)) && self.mutated.contains(name) {
            return Some(Val::Unknown);
        }
        Some(value)
    }

    /// Time spent copying a large value counts against the budget, so that a file of large
    /// strings and queries cannot take long.
    fn charge(&mut self, value: &Val<'a>) {
        let weight = match value {
            Val::Str(s) => s.len(),
            Val::Frame(f) => f.from.len(),
            Val::List(items) => items.len() * 16,
            _ => 0,
        };
        self.steps += weight / 1024;
    }

    fn bind(&mut self, name: &str, value: Val<'a>) {
        self.charge(&value);
        let value = match value {
            Val::Unknown if self.is_session_name(name) => Val::Session,
            Val::Frame(frame) if frame.label.is_none() => {
                let mut frame = Rc::unwrap_or_clone(frame);
                frame.label = is_simple(name).then(|| name.to_owned());
                Val::Frame(Rc::new(frame))
            }
            Val::Udf(existing) if existing.is_empty() => Val::Udf(name.to_owned()),
            other => other,
        };
        if self.declared.contains(name) {
            return;
        }
        let scope = self
            .locals
            .last()
            .map_or_else(|| Rc::clone(&self.globals), Rc::clone);
        self.put(&scope, name, value);
    }

    /// Sets a name in a scope, noting what it was where a branch may be undone.
    fn put(&mut self, scope: &Scope<'a>, name: &str, value: Val<'a>) {
        let old = scope.borrow_mut().insert(name.to_owned(), value);
        if self.recording > 0 {
            self.steps += 1;
            self.journal
                .push(Undo::Name(Rc::clone(scope), name.to_owned(), old));
        }
    }

    /// Binds a name in the scope around the comprehensions being read, which is where `:=` binds.
    fn bind_walrus(&mut self, name: &str, value: Val<'a>) {
        let inexact = self.comps.iter().any(|(_, exact)| !exact);
        let value = if inexact { Val::Unknown } else { value };
        let inside: HashSet<usize> = self.comps.iter().map(|(index, _)| *index).collect();
        let scope = (0..self.locals.len())
            .rev()
            .find(|i| !inside.contains(i))
            .and_then(|i| self.locals.get(i).cloned())
            .unwrap_or_else(|| Rc::clone(&self.globals));
        if !self.declared.contains(name) {
            self.put(&scope, name, value);
        }
    }

    fn assign(&mut self, target: &'a Expr, value: Val<'a>) {
        match target {
            Expr::Name(name) => self.bind(name.id.as_str(), value),
            Expr::Tuple(tuple) => self.assign_each(&tuple.elts, value),
            Expr::List(list) => self.assign_each(&list.elts, value),
            _ => {}
        }
    }

    fn assign_each(&mut self, targets: &'a [Expr], value: Val<'a>) {
        let items = match value {
            Val::List(items) if items.len() == targets.len() => items,
            _ => vec![Val::Unknown; targets.len()],
        };
        for (target, item) in targets.iter().zip(items) {
            self.assign(target, item);
        }
    }

    // Statements

    fn spend(&mut self) -> bool {
        self.steps += 1;
        if self.steps >= BUDGET && !self.exhausted {
            self.exhausted = true;
            self.job
                .problems
                .push(format!("{}:1: too large to read in full", self.path));
        }
        self.steps < BUDGET
    }

    /// Takes back what was changed since `mark` and returns what that was: each name changed and
    /// what it held at the end.
    fn take_since(&mut self, mark: usize) -> Touched<'a> {
        let entries = self.journal.split_off(mark);
        self.steps += entries.len();
        let mut touched = Touched::default();
        let mut seen: HashSet<(usize, String)> = HashSet::new();
        let mut seen_views: HashSet<String> = HashSet::new();
        for entry in &entries {
            match entry {
                Undo::Name(scope, name, _) => {
                    if seen.insert((Rc::as_ptr(scope) as usize, name.clone())) {
                        let value = scope.borrow().get(name).cloned();
                        touched.names.push((Rc::clone(scope), name.clone(), value));
                    }
                }
                Undo::View(name, _) => {
                    if seen_views.insert(name.clone()) {
                        touched.views.push((name.clone(), self.views.get(name)));
                    }
                }
            }
        }
        for entry in entries.into_iter().rev() {
            match entry {
                Undo::Name(scope, name, old) => {
                    let mut names = scope.borrow_mut();
                    match old {
                        Some(value) => {
                            names.insert(name, value);
                        }
                        None => {
                            names.remove(&name);
                        }
                    }
                }
                Undo::View(name, old) => self.views.set(&name, old),
            }
        }
        touched
    }

    /// The state after one of several ways the code went: a name is what the ways agree it is,
    /// and unknown where they differ or where one of them leaves it unbound. `before` counts the
    /// ways that changed nothing.
    fn merge_touched(&mut self, arms: Vec<Touched<'a>>, before: usize) {
        let total = arms.len() + before;
        let mut names: HashMap<(usize, String), Changed<'a>> = HashMap::new();
        let mut views: HashMap<String, Vec<Slot>> = HashMap::new();
        for arm in arms {
            self.steps += arm.names.len() + arm.views.len();
            for (scope, name, value) in arm.names {
                names
                    .entry((Rc::as_ptr(&scope) as usize, name))
                    .or_insert_with(|| (scope, Vec::new()))
                    .1
                    .push(value);
            }
            for (name, slot) in arm.views {
                views.entry(name).or_default().push(slot);
            }
        }
        for ((_, name), (scope, finals)) in names {
            let kept = scope.borrow().get(&name).cloned();
            let mut agree = finals
                .windows(2)
                .all(|pair| same_option(&pair[0], &pair[1]));
            if agree && finals.len() < total {
                agree = same_option(&finals[0], &kept);
            }
            let value = match (agree, finals.into_iter().next().flatten()) {
                (true, Some(value)) => value,
                (true, None) => continue,
                (false, _) => Val::Unknown,
            };
            self.put(&scope, &name, value);
        }
        for (name, slots) in views {
            let kept = self.views.get(&name);
            let mut agree = slots.windows(2).all(|pair| same_slot(&pair[0], &pair[1]));
            if agree && slots.len() < total {
                agree = same_slot(&slots[0], &kept);
            }
            let slot = if agree { slots[0].clone() } else { Some(None) };
            self.set_view(&name, slot);
        }
    }

    /// Puts a view back, or makes it not known, noting what it was.
    fn set_view(&mut self, name: &str, slot: Slot) {
        let old = self.views.get(name);
        self.views.set(name, slot);
        if self.recording > 0 {
            self.steps += 1;
            self.journal.push(Undo::View(name.to_owned(), old));
        }
    }

    /// Defines a temporary view, noting what the name was.
    fn define_view(&mut self, at: usize, name: &str, frame: &Frame) {
        let text = strip_markers(&frame.query());
        self.define_view_as(at, name, &text, Vec::new(), frame.ordered);
    }

    /// A view that `spark.sql` creates.
    fn define_text_view(&mut self, at: usize, name: &str, query: &str, columns: Vec<String>) {
        self.define_view_as(at, name, query, columns, true);
    }

    fn define_view_as(
        &mut self,
        at: usize,
        name: &str,
        text: &str,
        columns: Vec<String>,
        ordered: bool,
    ) {
        let old = self.views.get(name);
        self.steps += text.len() / 1024;
        let result = self.views.define(name, text, columns, ordered);
        if self.recording > 0 {
            self.steps += 1;
            self.journal.push(Undo::View(name.to_owned(), old));
        }
        if let Err(reason) = result {
            self.problem(at, &format!("{name}: {reason}"));
        }
    }

    /// Reads each of `count` alternatives from the state before them. `complete` says whether one
    /// of them always runs; if not, the state before is one more way the code can go on. In a
    /// loop, a way that ends in `break` or `continue` still reaches what follows the loop.
    fn alternatives(
        &mut self,
        count: usize,
        complete: bool,
        in_loop: bool,
        run: &mut dyn FnMut(&mut Self, usize) -> Flow<'a>,
    ) -> Vec<Flow<'a>> {
        let mark = self.journal.len();
        self.recording += 1;
        let mut arms = Vec::new();
        let mut jumped = Vec::new();
        let mut flows = Vec::new();
        for index in 0..count {
            let flow = run(self, index);
            let touched = self.take_since(mark);
            if flow.jump.is_some() {
                self.jumped = true;
            }
            if !flow.definite || (in_loop && flow.jump.is_some()) {
                arms.push(touched);
            } else if flow.jump.is_some() {
                // What a way that jumps changed reaches the loop's next turn and what follows it,
                // which this does not follow.
                jumped.push(touched);
            }
            flows.push(flow);
        }
        self.recording -= 1;
        if !arms.is_empty() {
            self.merge_touched(arms, usize::from(!complete));
        }
        for touched in jumped {
            for (scope, name, _) in touched.names {
                self.put(&scope, &name, Val::Unknown);
            }
            for (name, _) in touched.views {
                self.set_view(&name, Some(None));
            }
        }
        if !complete {
            flows.push(Flow::default());
        }
        flows
    }

    /// Runs the arms from the state before them.
    fn branch(&mut self, arms: &[&'a [Stmt]], complete: bool, in_loop: bool) -> Flow<'a> {
        let flows = self.alternatives(arms.len(), complete, in_loop, &mut |this, index| {
            this.exec_body(arms[index])
        });
        let mut flow = combine_flows(flows);
        if in_loop {
            flow.definite = false;
            flow.jump = None;
        }
        flow
    }

    fn exec_body(&mut self, body: &'a [Stmt]) -> Flow<'a> {
        let mut returned: Option<Val<'a>> = None;
        for statement in body {
            if !self.spend() {
                break;
            }
            let flow = self.exec(statement);
            if let Some(value) = flow.ret {
                returned = Some(match returned {
                    Some(existing) if same(&existing, &value) => existing,
                    Some(_) => Val::Unknown,
                    None => value,
                });
            }
            if flow.definite {
                return Flow {
                    ret: returned,
                    definite: true,
                    jump: flow.jump,
                };
            }
        }
        Flow {
            ret: returned,
            definite: false,
            jump: None,
        }
    }

    fn exec(&mut self, statement: &'a Stmt) -> Flow<'a> {
        match statement {
            Stmt::Assign(assign) => {
                let value = self.eval(&assign.value);
                for target in &assign.targets {
                    self.assign(target, value.clone());
                }
            }
            Stmt::AnnAssign(assign) => {
                if let Some(value) = &assign.value {
                    let value = self.eval(value);
                    self.assign(&assign.target, value);
                }
            }
            Stmt::AugAssign(assign) => {
                let value = self.eval(&assign.value);
                if let Expr::Name(name) = &*assign.target {
                    let current = self.lookup(name.id.as_str());
                    let joined = match (assign.op, current, value) {
                        (Operator::Add, Some(Val::Str(a)), Val::Str(b))
                            if a.len() + b.len() <= MAX_TEXT =>
                        {
                            Val::Str(a + &b)
                        }
                        _ => Val::Unknown,
                    };
                    self.bind(name.id.as_str(), joined);
                }
            }
            Stmt::Expr(expression) => {
                if let Expr::Call(call) = &*expression.value
                    && let Expr::Name(name) = &*call.func
                    && name.id.as_str() == CELL_CALL
                {
                    self.sql_cell(call);
                } else {
                    self.eval(&expression.value);
                }
            }
            Stmt::FunctionDef(def) => self.define(def),
            Stmt::ClassDef(class) => {
                // Methods are read as functions: each is run once, with what it is given unknown.
                self.exec_class(&class.body);
                self.bind(class.name.as_str(), Val::Unknown);
            }
            Stmt::Match(statement) => return self.exec_match(statement),
            Stmt::Return(statement) => {
                let value = statement
                    .value
                    .as_ref()
                    .map_or(Val::None, |value| self.eval(value));
                return Flow {
                    ret: Some(value),
                    definite: true,
                    jump: None,
                };
            }
            Stmt::Raise(_) => {
                return Flow {
                    ret: None,
                    definite: true,
                    jump: None,
                };
            }
            Stmt::Break(_) | Stmt::Continue(_) => {
                return Flow {
                    ret: None,
                    definite: true,
                    jump: Some(if matches!(statement, Stmt::Break(_)) {
                        Jump::Break
                    } else {
                        Jump::Continue
                    }),
                };
            }
            Stmt::If(statement) => {
                // A test that is settled picks its arm; others are alternatives.
                let mut arms: Vec<&'a [Stmt]> = Vec::new();
                let mut complete = false;
                let clauses = std::iter::once((Some(&*statement.test), &statement.body[..])).chain(
                    statement
                        .elif_else_clauses
                        .iter()
                        .map(|c| (c.test.as_ref(), &c.body[..])),
                );
                for (test, body) in clauses {
                    match test.map(|t| self.eval(t)) {
                        Some(Val::Bool(false)) => {}
                        Some(Val::Bool(true)) | None => {
                            arms.push(body);
                            complete = true;
                            break;
                        }
                        Some(_) => arms.push(body),
                    }
                }
                return match (arms.len(), complete) {
                    (0, _) => Flow::default(),
                    (1, true) => self.exec_body(arms[0]),
                    _ => self.branch(&arms, complete, false),
                };
            }
            Stmt::For(statement) => return self.exec_for(statement),
            Stmt::While(statement) => {
                self.eval(&statement.test);
                let entered = self.enter_loop();
                let flow = self.branch(&[&statement.body], false, true);
                self.leave_loop(entered);
                let after = self.exec_body(&statement.orelse);
                return Flow {
                    ret: flow.ret.or(after.ret),
                    definite: after.definite,
                    jump: after.jump,
                };
            }
            Stmt::With(statement) => {
                for item in &statement.items {
                    let value = self.eval(&item.context_expr);
                    if let Some(target) = &item.optional_vars {
                        self.assign(target, value);
                    }
                }
                return self.exec_body(&statement.body);
            }
            Stmt::Try(statement) => {
                // The body, then what follows it when nothing is raised, or a handler.
                let mut arms: Vec<Vec<&'a Stmt>> = Vec::new();
                arms.push(
                    statement
                        .body
                        .iter()
                        .chain(statement.orelse.iter())
                        .collect(),
                );
                for handler in &statement.handlers {
                    let ruff_python_ast::ExceptHandler::ExceptHandler(handler) = handler;
                    arms.push(handler.body.iter().collect());
                }
                let handlers = &statement.handlers;
                let flows = self.alternatives(arms.len(), true, false, &mut |this, index| {
                    if index > 0
                        && let Some(ruff_python_ast::ExceptHandler::ExceptHandler(handler)) =
                            handlers.get(index - 1)
                        && let Some(name) = &handler.name
                    {
                        this.bind(name.as_str(), Val::Unknown);
                    }
                    let mut flow = Flow::default();
                    for statement in &arms[index] {
                        let step = this.exec(statement);
                        flow = join_flows(flow, step);
                        if flow.definite {
                            break;
                        }
                    }
                    flow
                });
                let mut flow = combine_flows(flows);
                for step in &statement.finalbody {
                    let next = self.exec(step);
                    flow = join_flows(flow, next);
                }
                return flow;
            }
            _ => {}
        }
        Flow::default()
    }

    /// A class body has a scope of its own, which its methods do not see: they are read as
    /// functions of the scopes around the class.
    fn exec_class(&mut self, body: &'a [Stmt]) {
        let scope: Scope<'a> = Scope::default();
        self.locals.push(Rc::clone(&scope));
        self.in_class.push(self.locals.len());
        for statement in body {
            match statement {
                Stmt::FunctionDef(def) => self.define(def),
                Stmt::ClassDef(class) => {
                    self.exec_class(&class.body);
                }
                _ => {}
            }
        }
        self.in_class.pop();
        self.locals.pop();
        scope.borrow_mut().clear();
    }

    /// A `match`: every case is an alternative, whose captured names are not known.
    fn exec_match(&mut self, statement: &'a ruff_python_ast::StmtMatch) -> Flow<'a> {
        self.eval(&statement.subject);
        let complete = statement.cases.iter().any(|case| {
            case.guard.is_none()
                && matches!(&case.pattern, Pattern::MatchAs(m) if m.pattern.is_none())
        });
        let cases = &statement.cases;
        let flows = self.alternatives(cases.len(), complete, false, &mut |this, index| {
            let case = &cases[index];
            let mut names = Vec::new();
            pattern_names(&case.pattern, &mut names);
            for name in names {
                this.bind(&name, Val::Unknown);
            }
            if let Some(guard) = &case.guard {
                this.eval(guard);
            }
            this.exec_body(&case.body)
        });
        combine_flows(flows)
    }

    /// Starts reading a loop: what it changes is noted, so that it can be made unknown if a
    /// `break` or `continue` in it makes the loop's turns differ.
    fn enter_loop(&mut self) -> (usize, usize, bool) {
        let entered = (self.journal.len(), self.recording, self.jumped);
        self.recording += 1;
        self.jumped = false;
        entered
    }

    fn leave_loop(&mut self, (mark, outer, before): (usize, usize, bool)) {
        self.recording = outer;
        if self.jumped {
            let mut names: Vec<(Scope<'a>, String)> = Vec::new();
            let mut views: Vec<String> = Vec::new();
            for entry in &self.journal[mark..] {
                match entry {
                    Undo::Name(scope, name, _) => names.push((Rc::clone(scope), name.clone())),
                    Undo::View(name, _) => views.push(name.clone()),
                }
            }
            self.steps += names.len() + views.len();
            if outer == 0 {
                self.journal.truncate(mark);
            }
            for (scope, name) in names {
                self.put(&scope, &name, Val::Unknown);
            }
            for name in views {
                self.set_view(&name, Some(None));
            }
        } else if outer == 0 {
            self.journal.truncate(mark);
        }
        self.jumped |= before;
    }

    fn exec_for(&mut self, statement: &'a ruff_python_ast::StmtFor) -> Flow<'a> {
        let items = match self.eval(&statement.iter) {
            Val::List(items) if items.len() <= UNROLL => Some(items),
            _ => None,
        };
        let entered = self.enter_loop();
        let mut flow = Flow::default();
        match items {
            Some(items) => {
                for item in items {
                    self.assign(&statement.target, item);
                    let step = self.exec_body(&statement.body);
                    match (step.definite, step.jump) {
                        (true, Some(Jump::Continue)) => {
                            flow = join_flows(
                                flow,
                                Flow {
                                    definite: false,
                                    jump: None,
                                    ..step
                                },
                            );
                        }
                        (true, Some(Jump::Break)) => {
                            flow = join_flows(
                                flow,
                                Flow {
                                    definite: false,
                                    jump: None,
                                    ..step
                                },
                            );
                            break;
                        }
                        _ => {
                            flow = join_flows(flow, step);
                            if flow.definite {
                                self.leave_loop(entered);
                                return flow;
                            }
                        }
                    }
                }
            }
            None => {
                self.assign(&statement.target, Val::Unknown);
                flow = self.branch(&[&statement.body], false, true);
                // The loop's own variable is unbound for what follows.
                self.assign(&statement.target, Val::Unknown);
            }
        }
        self.leave_loop(entered);
        let after = self.exec_body(&statement.orelse);
        join_flows(flow, after)
    }

    fn define(&mut self, def: &'a StmtFunctionDef) {
        let in_class = self.in_class.last() == Some(&self.locals.len());
        if !in_class {
            self.functions.insert(def.name.to_string(), def);
        }
        // A method does not see the scope of its class.
        let chain = self.capture(self.locals.len() - usize::from(in_class));
        let mut defaults = Vec::new();
        for parameter in def.parameters.iter_non_variadic_params() {
            if let Some(default) = &parameter.default {
                let default: &'a Expr = default;
                let value = self.eval(default);
                defaults.push((parameter.parameter.name.to_string(), value));
            }
        }
        let closure = Rc::new(Closure {
            def,
            chain,
            defaults,
        });
        self.bind(def.name.as_str(), Val::Function(Rc::clone(&closure)));
        let mut dataset: Option<(String, Option<&'a ExprCall>)> = None;
        let mut flow: Option<Option<String>> = None;
        let mut expectations: Vec<(String, String, String)> = Vec::new();
        for decorator in &def.decorator_list {
            let expression = &decorator.expression;
            let (func, call) = match expression {
                Expr::Call(call) => (&*call.func, Some(call)),
                other => (other, None),
            };
            let Some(full) = dotted(func) else { continue };
            let head = full.split('.').next().unwrap_or_default();
            let last = full.rsplit('.').next().unwrap_or_default();
            if matches!(last, "udf" | "pandas_udf" | "udtf") {
                self.bind(def.name.as_str(), Val::Udf(def.name.to_string()));
                self.ran.insert(def_key(def));
                continue;
            }
            let pipeline = self.modules.get(head) == Some(&Module::Pipelines)
                || self
                    .builtins
                    .get(head)
                    .is_some_and(|b| b.starts_with("dlt."));
            if !pipeline {
                continue;
            }
            match last {
                "table" | "view" | "materialized_view" | "temporary_view" | "create_table"
                | "create_view" => {
                    dataset = Some((last.to_owned(), call));
                }
                "append_flow" => {
                    let target = call.and_then(|c| {
                        let args = self.args(c);
                        args.string(0, "target")
                    });
                    flow = Some(target);
                }
                name if name.starts_with("expect") => {
                    if let Some(call) = call {
                        let args = self.args(call);
                        let action = if name.ends_with("or_drop") {
                            "drop"
                        } else if name.ends_with("or_fail") {
                            "fail"
                        } else {
                            "warn"
                        };
                        if name.contains("expect_all") || name.starts_with("expect_all") {
                            if let Some(Val::Dict(items)) = args.get(0, "expectations") {
                                for (key, value) in items {
                                    if let Val::Str(constraint) = value {
                                        expectations.push((
                                            key.clone(),
                                            constraint.clone(),
                                            action.to_owned(),
                                        ));
                                    }
                                }
                            }
                        } else if let (Some(label), Some(constraint)) =
                            (args.string(0, "name"), args.string(1, "constraint"))
                        {
                            expectations.push((label, constraint, action.to_owned()));
                        }
                    }
                }
                _ => {}
            }
        }
        if dataset.is_none() && flow.is_none() {
            return;
        }
        self.ran.insert(def_key(def));
        let at = definition_line(self.source, def);
        let name = match &dataset {
            Some((_, Some(call))) => {
                let args = self.args(call);
                match args.get(0, "name") {
                    None => Some(def.name.to_string()),
                    Some(Val::Str(name)) => Some(name.clone()),
                    // A name given but not known: the function's own name is not a guess to make.
                    Some(_) => None,
                }
            }
            Some((_, None)) => Some(def.name.to_string()),
            None => None,
        };
        let target = match (&dataset, &flow) {
            (_, Some(Some(target))) => Some(self.dataset_name(target)),
            (Some(_), _) => match name {
                Some(name) => Some(self.dataset_name(&name)),
                None => {
                    self.problem(at, "a dataset whose name is built at run time is not read");
                    return;
                }
            },
            _ => None,
        };
        let returned = self.run_function(&closure, &[], &[]);
        let Some(target) = target else {
            self.problem(at, "a flow without a target table is not read");
            return;
        };
        for (label, constraint, action) in expectations {
            self.job.expectations.push(Expectation {
                line: at,
                target: target.clone(),
                name: label,
                constraint,
                action,
            });
        }
        match returned {
            Some(Val::Frame(frame)) => {
                let sql = if flow.is_some() {
                    format!("INSERT INTO {target} {}", frame.query())
                } else if matches!(&dataset, Some((kind, _)) if kind.ends_with("view")) {
                    format!("CREATE OR REPLACE VIEW {target} AS {}", frame.query())
                } else {
                    format!("CREATE TABLE {target} AS {}", frame.query())
                };
                self.emit(at, sql);
            }
            _ => self.problem(
                at,
                &format!("{target}: the DataFrame this function returns is not read"),
            ),
        }
    }

    /// What a function defined here sees besides the module: the scopes around it, as they will
    /// be when it runs.
    fn chain(&mut self) -> Chain<'a> {
        self.capture(self.locals.len())
    }

    fn capture(&mut self, upto: usize) -> Chain<'a> {
        let scopes: Vec<Scope<'a>> = self.locals[..upto].to_vec();
        for scope in &scopes {
            if self.captured_ids.insert(Rc::as_ptr(scope) as usize) {
                self.captured.push(Rc::clone(scope));
            }
        }
        Rc::new(scopes)
    }

    /// Runs the body of a function with the given arguments, in the scopes it was defined in and
    /// no others: what its caller has bound is not visible to it.
    fn run_function(
        &mut self,
        closure: &Rc<Closure<'a>>,
        positional: &[Val<'a>],
        keywords: &[(String, Val<'a>)],
    ) -> Option<Val<'a>> {
        let def = closure.def;
        if self.inline >= INLINE_DEPTH {
            let at = line(self.source, def);
            self.problem(at, "functions call one another too deeply to read");
            return None;
        }
        self.ran.insert(def_key(def));
        let mut scope = HashMap::new();
        let params: Vec<_> = def.parameters.iter_non_variadic_params().collect();
        for (index, parameter) in params.iter().enumerate() {
            let name = parameter.parameter.name.as_str();
            let given = positional.get(index).cloned().or_else(|| {
                keywords
                    .iter()
                    .find(|(k, _)| k == name)
                    .map(|(_, v)| v.clone())
            });
            // A default is what it was where the function was defined, not where it is called.
            let value = given
                .or_else(|| {
                    closure
                        .defaults
                        .iter()
                        .find(|(k, _)| k == name)
                        .map(|(_, v)| v.clone())
                })
                .unwrap_or(Val::Unknown);
            let value = match value {
                Val::Unknown if self.is_session_name(name) => Val::Session,
                other => other,
            };
            scope.insert(name.to_owned(), value);
        }
        let own: Scope<'a> = Rc::new(RefCell::new(scope));
        let mut inside: Vec<Scope<'a>> = closure.chain.to_vec();
        inside.push(own);
        let outer = std::mem::replace(&mut self.locals, inside);
        let outer_classes = std::mem::take(&mut self.in_class);
        let outer_comps = std::mem::take(&mut self.comps);
        self.inline += 1;
        let flow = self.exec_body(&def.body);
        self.inline -= 1;
        self.locals = outer;
        self.in_class = outer_classes;
        self.comps = outer_comps;
        flow.ret
    }

    /// Runs a function nobody called, with what it is given unknown.
    fn run_alone(&mut self, def: &'a StmtFunctionDef) {
        let closure = Rc::new(Closure {
            def,
            chain: Rc::default(),
            defaults: Vec::new(),
        });
        self.run_function(&closure, &[], &[]);
    }

    /// The DataFrame that reads `name`: a temporary view of this file as its query, else the
    /// table.
    fn relation(&self, name: &str) -> Frame {
        match self.views.get(name) {
            // Read by name: the view is put in front of the statement that reads it, once.
            Some(view) => {
                let mut frame = Frame::table(name);
                frame.ordered = view.is_some_and(|v| v.ordered);
                frame
            }
            None => Frame::table(&self.dataset_name(name)),
        }
    }

    /// A SQL cell of a notebook, read where the notebook's Python reaches it.
    fn sql_cell(&mut self, call: &'a ExprCall) {
        let index = match call.arguments.args.first() {
            Some(Expr::NumberLiteral(n)) => n.value.as_int().and_then(|i| i.as_usize()),
            _ => None,
        };
        let Some(cell) = index.and_then(|i| self.cells.get(i)).cloned() else {
            return;
        };
        self.steps += cell.text.len() / 1024;
        let path = self.path.clone();
        super::sql_cell(
            &path,
            &cell.text,
            cell.first_line,
            &mut self.job,
            &mut self.views,
        );
    }

    /// The name a pipeline gives a dataset: `LIVE.` is its own prefix only in a pipeline.
    fn dataset_name(&self, name: &str) -> String {
        if self.pipeline {
            without_live(name).to_owned()
        } else {
            name.to_owned()
        }
    }

    // Expressions

    fn args(&mut self, call: &'a ExprCall) -> Args<'a> {
        let mut pos = Vec::new();
        for argument in &call.arguments.args {
            match argument {
                Expr::Starred(starred) => match self.eval(&starred.value) {
                    Val::List(items) => pos.extend(items),
                    other => pos.push(other),
                },
                other => pos.push(self.eval(other)),
            }
        }
        let mut kw = Vec::new();
        for Keyword { arg, value, .. } in call.arguments.keywords.iter() {
            match arg {
                Some(name) => kw.push((name.to_string(), self.eval(value))),
                None => {
                    self.eval(value);
                }
            }
        }
        Args { pos, kw }
    }

    fn eval(&mut self, expression: &'a Expr) -> Val<'a> {
        let value = self.eval_node(expression);
        if weight(&value) > MAX_TEXT || list_len(&value) > MAX_LIST {
            let at = line(self.source, expression);
            self.problem(at, "a value too large to read");
            return Val::Unknown;
        }
        value
    }

    fn eval_node(&mut self, expression: &'a Expr) -> Val<'a> {
        let Some(_level) = self.depth.enter() else {
            return Val::Unknown;
        };
        if !self.spend() {
            return Val::Unknown;
        }
        match expression {
            Expr::StringLiteral(literal) => Val::Str(literal.value.to_string()),
            Expr::NumberLiteral(_) => match crate::pysyntax::nodes::literal(expression) {
                Some(crate::pysyntax::value::Value::Int(digits)) => Val::Num(digits),
                Some(crate::pysyntax::value::Value::Float(f)) => Val::Num(text::float_repr(f)),
                _ => Val::Unknown,
            },
            Expr::BooleanLiteral(b) => Val::Bool(b.value),
            Expr::NoneLiteral(_) => Val::None,
            Expr::FString(fstring) => self.fold_fstring(fstring),
            Expr::Name(name) => self.name(name.id.as_str()),
            Expr::List(list) => self.sequence(&list.elts),
            Expr::Tuple(tuple) => self.sequence(&tuple.elts),
            Expr::Set(set) => self.sequence(&set.elts),
            Expr::Dict(dict) => {
                let mut items = Vec::new();
                for item in &dict.items {
                    let value = self.eval(&item.value);
                    match item.key.as_ref().map(|key| self.eval(key)) {
                        Some(Val::Str(key)) => items.push((key, value)),
                        _ => return Val::Unknown,
                    }
                }
                Val::Dict(items)
            }
            Expr::Lambda(lambda) => Val::Lambda(lambda, self.chain()),
            Expr::BinOp(op) => {
                let (left, right) = (self.eval(&op.left), self.eval(&op.right));
                self.binary(op.op, left, right)
            }
            Expr::UnaryOp(op) => {
                let value = self.eval(&op.operand);
                if let (UnaryOp::Not, Val::Bool(b)) = (op.op, &value) {
                    return Val::Bool(!b);
                }
                match (op.op, self.expr_sql(&value, true)) {
                    (UnaryOp::Not | UnaryOp::Invert, Some(sql)) if is_column(&value) => {
                        Val::Col(format!("(NOT {sql})"))
                    }
                    (UnaryOp::USub, Some(sql)) if is_column(&value) => {
                        Val::Col(format!("(-{sql})"))
                    }
                    (UnaryOp::USub, _) => match value {
                        Val::Num(n) => Val::Num(format!("-{n}")),
                        _ => Val::Unknown,
                    },
                    (UnaryOp::UAdd, _) => value,
                    _ => Val::Unknown,
                }
            }
            Expr::Compare(compare) => {
                let left = self.eval(&compare.left);
                let rights: Vec<Val<'a>> =
                    compare.comparators.iter().map(|c| self.eval(c)).collect();
                match (compare.ops.as_ref(), rights.as_slice()) {
                    ([op], [right]) if settled(&left, op, right).is_some() => {
                        Val::Bool(settled(&left, op, right).unwrap_or(false))
                    }
                    ([op], [right]) if is_column(&left) || is_column(right) => {
                        let symbol = match op {
                            CmpOp::Eq => "=",
                            CmpOp::NotEq => "<>",
                            CmpOp::Lt => "<",
                            CmpOp::LtE => "<=",
                            CmpOp::Gt => ">",
                            CmpOp::GtE => ">=",
                            _ => return Val::Unknown,
                        };
                        match (self.expr_sql(&left, true), self.expr_sql(right, true)) {
                            (Some(a), Some(b)) => Val::Col(format!("({a} {symbol} {b})")),
                            _ => Val::Unknown,
                        }
                    }
                    _ => Val::Unknown,
                }
            }
            Expr::Subscript(subscript) => {
                let base = self.eval(&subscript.value);
                let key = self.eval(&subscript.slice);
                match (base, key) {
                    (Val::Frame(frame), Val::Str(name)) => self.frame_column(&frame, &name),
                    (Val::Dict(items), Val::Str(key)) => items
                        .into_iter()
                        .find(|(k, _)| *k == key)
                        .map_or(Val::Unknown, |(_, v)| v),
                    (Val::List(items), Val::Num(n)) => n
                        .parse::<usize>()
                        .ok()
                        .and_then(|i| items.get(i).cloned())
                        .unwrap_or(Val::Unknown),
                    _ => Val::Unknown,
                }
            }
            Expr::Attribute(attribute) => {
                let base = self.eval(&attribute.value);
                self.attribute(base, attribute.attr.as_str())
            }
            Expr::Call(call) => self.call(call),
            Expr::Await(awaited) => self.eval(&awaited.value),
            Expr::BoolOp(operation) => {
                // Every operand is read for the writes in it; which one is the value is not known.
                let values: Vec<Val<'a>> = operation.values.iter().map(|v| self.eval(v)).collect();
                let all = |wanted: bool| {
                    values
                        .iter()
                        .all(|v| matches!(v, Val::Bool(b) if *b == wanted))
                };
                let any = |wanted: bool| {
                    values
                        .iter()
                        .any(|v| matches!(v, Val::Bool(b) if *b == wanted))
                };
                match operation.op {
                    ruff_python_ast::BoolOp::And if any(false) => Val::Bool(false),
                    ruff_python_ast::BoolOp::And if all(true) => Val::Bool(true),
                    ruff_python_ast::BoolOp::Or if any(true) => Val::Bool(true),
                    ruff_python_ast::BoolOp::Or if all(false) => Val::Bool(false),
                    _ => Val::Unknown,
                }
            }
            Expr::Named(named) => {
                let value = self.eval(&named.value);
                if let Expr::Name(target) = &*named.target {
                    self.bind_walrus(target.id.as_str(), value.clone());
                }
                value
            }
            Expr::ListComp(c) => self.comprehension(&c.generators, &[&c.elt]),
            Expr::SetComp(c) => self.comprehension(&c.generators, &[&c.elt]),
            Expr::Generator(c) => self.comprehension(&c.generators, &[&c.elt]),
            Expr::DictComp(c) => {
                let mut elements: Vec<&'a Expr> = c.key.iter().map(|k| &**k).collect();
                elements.push(&c.value);
                self.comprehension(&c.generators, &elements)
            }
            Expr::If(branch) => {
                // Both arms are read; the value is the one a name or string test settles, else
                // unknown.
                let first = self.eval(&branch.body);
                let second = self.eval(&branch.orelse);
                match (&first, &second) {
                    (Val::Str(a), Val::Str(b)) if a == b => first,
                    _ => Val::Unknown,
                }
            }
            _ => Val::Unknown,
        }
    }

    /// A comprehension's element read for what it does: over a short literal list once for each
    /// item, otherwise once with its variable unknown. Its value is not followed.
    fn comprehension(
        &mut self,
        generators: &'a [ruff_python_ast::Comprehension],
        elements: &[&'a Expr],
    ) -> Val<'a> {
        let mut scope: HashMap<String, Val<'a>> = HashMap::new();
        let mut unrolled: Option<(&'a Expr, Vec<Val<'a>>)> = None;
        for (index, generator) in generators.iter().enumerate() {
            let iterable = self.eval(&generator.iter);
            if index == 0
                && generators.len() == 1
                && generator.ifs.is_empty()
                && let Val::List(items) = iterable
                && items.len() <= UNROLL
            {
                unrolled = Some((&generator.target, items));
            }
            let mut names = Vec::new();
            collect_targets(&generator.target, &mut names);
            for name in names {
                scope.insert(name, Val::Unknown);
            }
        }
        self.locals.push(Rc::new(RefCell::new(scope)));
        self.comps.push((self.locals.len() - 1, unrolled.is_some()));
        match unrolled {
            Some((target, items)) => {
                for item in items {
                    self.assign(target, item);
                    for element in elements {
                        self.eval(element);
                    }
                }
            }
            None => {
                for generator in generators {
                    for condition in &generator.ifs {
                        self.eval(condition);
                    }
                }
                for element in elements {
                    self.eval(element);
                }
            }
        }
        // What the comprehension bound is its own; names assigned inside it do not escape.
        self.comps.pop();
        self.locals.pop();
        Val::Unknown
    }

    fn sequence(&mut self, elements: &'a [Expr]) -> Val<'a> {
        let mut items = Vec::new();
        let mut total = 0;
        for element in elements {
            let before = items.len();
            match element {
                Expr::Starred(starred) => match self.eval(&starred.value) {
                    Val::List(more) => items.extend(more),
                    _ => items.push(Val::Unknown),
                },
                other => items.push(self.eval(other)),
            }
            total += items[before..]
                .iter()
                .map(|v| weight(v) + 16)
                .sum::<usize>();
            if items.len() > MAX_LIST || total > MAX_TEXT {
                return Val::Unknown;
            }
        }
        Val::List(items)
    }

    fn fold_fstring(&mut self, fstring: &'a ruff_python_ast::ExprFString) -> Val<'a> {
        let mut out = String::new();
        for part in fstring.value.as_slice() {
            match part {
                FStringPart::Literal(literal) => out.push_str(&literal.value),
                FStringPart::FString(f) => {
                    for element in &f.elements {
                        match element {
                            InterpolatedStringElement::Literal(l) => out.push_str(&l.value),
                            InterpolatedStringElement::Interpolation(i) => {
                                if i.debug_text.is_some()
                                    || i.conversion != ruff_python_ast::ConversionFlag::None
                                {
                                    return Val::Unknown;
                                }
                                if i.format_spec.is_some() {
                                    return Val::Unknown;
                                }
                                match self.eval(&i.expression) {
                                    Val::Str(s) | Val::Num(s) => out.push_str(&s),
                                    _ => return Val::Unknown,
                                }
                                if out.len() > MAX_TEXT {
                                    return Val::Unknown;
                                }
                            }
                        }
                    }
                }
            }
        }
        Val::Str(out)
    }

    fn name(&mut self, name: &str) -> Val<'a> {
        if let Some(value) = self.lookup(name) {
            return value;
        }
        if let Some(module) = self.modules.get(name) {
            return Val::Module(*module);
        }
        if let Some(real) = self.builtins.get(name) {
            return Val::Builtin(real.clone());
        }
        if let Some(def) = self.functions.get(name) {
            return Val::Function(Rc::new(Closure {
                def,
                chain: Rc::default(),
                defaults: Vec::new(),
            }));
        }
        if self.is_session_name(name) {
            return Val::Session;
        }
        Val::Unknown
    }

    fn attribute(&mut self, base: Val<'a>, attr: &str) -> Val<'a> {
        match base {
            Val::Session => match attr {
                "read" | "readStream" => Val::Reader(Rc::new(None)),
                "udf" => Val::Module(Module::Registry),
                _ => Val::Unknown,
            },
            Val::Frame(frame) => match attr {
                "write" => Val::Writer(Rc::new(Writer {
                    frame: Some(Rc::unwrap_or_clone(frame)),
                    ..Writer::default()
                })),
                "writeStream" => Val::Writer(Rc::new(Writer {
                    frame: Some(Rc::unwrap_or_clone(frame)),
                    ..Writer::default()
                })),
                "na" | "stat" => Val::Frame(frame),
                "columns" | "schema" | "dtypes" | "rdd" | "isStreaming" | "sparkSession" => {
                    Val::Unknown
                }
                column => self.frame_column(&frame, column),
            },
            Val::Unknown if self.is_session_name(attr) => Val::Session,
            // A write of a DataFrame the reader could not follow is still a write: it is reported
            // when it reaches a sink, so that no table is silently missing.
            Val::Unknown if attr == "write" || attr == "writeStream" => {
                Val::Writer(Rc::new(Writer::default()))
            }
            Val::Module(Module::Window) => match attr {
                "unboundedPreceding" => Val::Str("UNBOUNDED PRECEDING".into()),
                "unboundedFollowing" => Val::Str("UNBOUNDED FOLLOWING".into()),
                "currentRow" => Val::Str("CURRENT ROW".into()),
                _ => Val::Unknown,
            },
            _ => Val::Unknown,
        }
    }

    fn frame_column(&mut self, frame: &Frame, name: &str) -> Val<'a> {
        // Qualified only if a join the column is used in names this side, which `settle` decides.
        match frame.alias.as_ref().or(frame.label.as_ref()) {
            Some(qualifier) => Val::Col(format!("\u{27e6}{qualifier}\u{27e7}{}", column_ref(name))),
            None => Val::Col(column_ref(name)),
        }
    }

    /// A value as SQL: a column or expression as itself, and a Python string as a column when
    /// `literal` is false and as a string literal when it is true.
    fn expr_sql(&self, value: &Val<'a>, literal: bool) -> Option<String> {
        match value {
            Val::Col(sql) => Some(sql.clone()),
            Val::Named(sql, _) => Some(sql.clone()),
            Val::Case(case) => Some(render_case(case)),
            Val::Str(s) if literal => Some(quote(s)),
            Val::Str(s) => Some(column_ref(s)),
            Val::Num(n) => Some(n.clone()),
            Val::Bool(true) => Some("TRUE".into()),
            Val::Bool(false) => Some("FALSE".into()),
            Val::None => Some("NULL".into()),
            _ => None,
        }
    }

    fn binary(&mut self, op: Operator, left: Val<'a>, right: Val<'a>) -> Val<'a> {
        if let (Operator::Add, Val::Str(a), Val::Str(b)) = (op, &left, &right) {
            return Val::Str(format!("{a}{b}"));
        }
        if !is_column(&left) && !is_column(&right) {
            return Val::Unknown;
        }
        let (Some(a), Some(b)) = (self.expr_sql(&left, true), self.expr_sql(&right, true)) else {
            return Val::Unknown;
        };
        let symbol = match op {
            Operator::Add => "+",
            Operator::Sub => "-",
            Operator::Mult => "*",
            Operator::Div => "/",
            Operator::Mod => "%",
            Operator::BitAnd => "AND",
            Operator::BitOr => "OR",
            Operator::Pow => return Val::Col(format!("POWER({a}, {b})")),
            Operator::FloorDiv => return Val::Col(format!("FLOOR({a} / {b})")),
            _ => return Val::Unknown,
        };
        Val::Col(format!("({a} {symbol} {b})"))
    }

    // Calls

    fn call(&mut self, call: &'a ExprCall) -> Val<'a> {
        match &*call.func {
            Expr::Attribute(attribute) => {
                let base = self.eval(&attribute.value);
                let at = line(self.source, &attribute.attr);
                self.method(base, attribute.attr.as_str(), call, at)
            }
            Expr::Name(name) => {
                let value = self.name(name.id.as_str());
                let at = line(self.source, call);
                self.call_value(value, name.id.as_str(), call, at)
            }
            other => {
                let value = self.eval(other);
                let at = line(self.source, call);
                self.call_value(value, call_name(other).unwrap_or(""), call, at)
            }
        }
    }

    fn call_value(&mut self, value: Val<'a>, name: &str, call: &'a ExprCall, at: usize) -> Val<'a> {
        match value {
            Val::Function(closure) => {
                let args = self.args(call);
                self.run_function(&closure, &args.pos, &args.kw)
                    .unwrap_or(Val::None)
            }
            Val::Lambda(lambda, around) => {
                let args = self.args(call);
                self.run_lambda(lambda, &around, &args.pos)
            }
            Val::Udf(udf) => {
                let args = self.args(call);
                let inner = self.join_args(&args.pos, &[]);
                let label = if udf.is_empty() { name.to_owned() } else { udf };
                self.problem(
                    at,
                    &format!(
                        "{label}: the body of a Python UDF is not read, so its column depends on its arguments only"
                    ),
                );
                Val::Col(format!("{label}({inner})"))
            }
            Val::Builtin(real) => {
                let args = self.args(call);
                self.builtin(&real, &args, at)
            }
            Val::Unknown if self.star_import || type_sql(name).is_some() => {
                let args = self.args(call);
                self.builtin(name, &args, at)
            }
            _ => {
                // Arguments are still read, so a write inside them is found.
                self.args(call);
                Val::Unknown
            }
        }
    }

    fn run_lambda(
        &mut self,
        lambda: &'a ExprLambda,
        around: &Chain<'a>,
        given: &[Val<'a>],
    ) -> Val<'a> {
        if self.inline >= INLINE_DEPTH {
            return Val::Unknown;
        }
        let mut scope = HashMap::new();
        if let Some(parameters) = &lambda.parameters {
            for (parameter, value) in parameters.iter_non_variadic_params().zip(given) {
                scope.insert(parameter.parameter.name.to_string(), value.clone());
            }
        }
        let mut inside: Vec<Scope<'a>> = around.to_vec();
        inside.push(Rc::new(RefCell::new(scope)));
        let outer = std::mem::replace(&mut self.locals, inside);
        let outer_classes = std::mem::take(&mut self.in_class);
        let outer_comps = std::mem::take(&mut self.comps);
        self.inline += 1;
        let value = self.eval(&lambda.body);
        self.inline -= 1;
        self.locals = outer;
        self.in_class = outer_classes;
        self.comps = outer_comps;
        value
    }

    fn method(&mut self, base: Val<'a>, name: &str, call: &'a ExprCall, at: usize) -> Val<'a> {
        match base {
            Val::Session => self.session_method(name, call, at),
            Val::Reader(format) => self.reader_method(&format, name, call, at),
            Val::Frame(frame) => {
                let mut result = self.frame_method(&frame, name, call, at);
                // What is made of a frame whose column order is not known, and whose columns are
                // not named, has an order that is not known either.
                if let Val::Frame(next) = &result
                    && !frame.ordered
                    && next.ordered
                    && next.cols.is_none()
                {
                    let mut unordered = (**next).clone();
                    unordered.ordered = false;
                    result = Val::Frame(Rc::new(unordered));
                }
                self.checked(result, &frame, at)
            }
            Val::Group(group) => self.group_method(&group, name, call, at),
            Val::Writer(writer) => self.writer_method(&writer, name, call, at),
            Val::Module(Module::Functions) => {
                let args = self.args(call);
                self.builtin(name, &args, at)
            }
            Val::Module(Module::Window) => {
                let args = self.args(call);
                self.window_method(&Window::default(), name, &args)
            }
            Val::Module(Module::Pipelines) => self.pipeline_function(name, call, at),
            Val::Module(Module::Registry) => {
                let args = self.args(call);
                if name == "register"
                    && let Some(label) = args.string(0, "name")
                {
                    self.job.problems.push(format!(
                        "{}:{at}: {label}: the body of a registered UDF is not read",
                        self.path
                    ));
                }
                Val::Unknown
            }
            Val::Window(window) => {
                let args = self.args(call);
                self.window_method(&window, name, &args)
            }
            Val::Col(_) | Val::Named(..) | Val::Case(_) | Val::Str(_) | Val::Num(_) => {
                let args = self.args(call);
                self.column_method(base, name, &args, at)
            }
            Val::Builtin(real) if real.starts_with("dlt.") => {
                self.args(call);
                Val::Unknown
            }
            Val::Builtin(real) if real == "DeltaTable" => {
                let args = self.args(call);
                let target = match name {
                    "forName" => args.string(1, "tableOrViewName"),
                    "forPath" => args.string(1, "path").map(|p| path_relation(&p)),
                    _ => None,
                };
                match target.filter(|t| valid_table(t)) {
                    Some(target) => Val::Delta(Rc::new(Delta {
                        target,
                        source: None,
                    })),
                    None => {
                        self.problem(
                            at,
                            "a Delta table whose name is built at run time is not read",
                        );
                        Val::Unknown
                    }
                }
            }
            Val::Delta(delta) => self.delta_method(&delta, name, call, at),
            _ => {
                self.args(call);
                Val::Unknown
            }
        }
    }

    /// A merge into a Delta table: the tables are read, how its columns map is not.
    fn delta_method(
        &mut self,
        delta: &Delta,
        name: &str,
        call: &'a ExprCall,
        at: usize,
    ) -> Val<'a> {
        let args = self.args(call);
        match name {
            "alias" | "as_" => Val::Delta(Rc::new(delta.clone())),
            "toDF" => Val::Frame(Rc::new(Frame::table(&delta.target))),
            "merge" => match args.get(0, "source") {
                Some(Val::Frame(source)) => Val::Delta(Rc::new(Delta {
                    target: delta.target.clone(),
                    source: Some((**source).clone()),
                })),
                _ => {
                    self.problem(at, "a merge whose source is not read");
                    Val::Unknown
                }
            },
            _ if name.starts_with("when") => Val::Delta(Rc::new(delta.clone())),
            "execute" => {
                if let Some(source) = &delta.source {
                    self.problem(
                        at,
                        &format!(
                            "merge into {}: only the tables it reads and writes are recorded, not its columns",
                            delta.target
                        ),
                    );
                    let sql = format!("INSERT INTO {} {}", delta.target, source.query());
                    self.emit_as(at, sql, true);
                }
                Val::Unknown
            }
            _ => Val::Unknown,
        }
    }

    /// A DataFrame made from `frame`: one more query deep if it wraps it, and refused when the
    /// queries are nested too deeply or hold too much text.
    fn checked(&mut self, result: Val<'a>, frame: &Frame, at: usize) -> Val<'a> {
        let Val::Frame(mut made) = result else {
            return result;
        };
        let wraps = made.from != frame.from || made.filters.len() != frame.filters.len();
        let depth = if made.exact_depth {
            made.depth
        } else {
            made.depth.max(frame.depth + usize::from(wraps))
        };
        if depth > MAX_NESTING {
            self.problem(at, "too deeply nested to read");
            return Val::Unknown;
        }
        if weight(&Val::Frame(made.clone())) > MAX_TEXT {
            self.problem(at, "too large to read");
            return Val::Unknown;
        }
        if made.depth != depth {
            Rc::make_mut(&mut made).depth = depth;
        }
        Val::Frame(made)
    }

    fn join_args(&self, values: &[Val<'a>], literal: &[usize]) -> String {
        let mut out = Vec::new();
        for (index, value) in values.iter().enumerate() {
            match value {
                Val::List(items) => {
                    for item in items {
                        if let Some(sql) = self.expr_sql(item, literal.contains(&index)) {
                            out.push(sql);
                        }
                    }
                }
                other => {
                    if let Some(sql) = self.expr_sql(other, literal.contains(&index)) {
                        out.push(sql);
                    }
                }
            }
        }
        out.join(", ")
    }

    /// A function of `pyspark.sql.functions`, by its name.
    fn builtin(&mut self, name: &str, args: &Args<'a>, at: usize) -> Val<'a> {
        if let Some(real) = name.strip_prefix("dlt.") {
            let _ = real;
            return Val::Unknown;
        }
        if let Some(sql) = type_sql(name) {
            let detail = match (name, args.pos.as_slice()) {
                ("DecimalType", [Val::Num(p), Val::Num(s)]) => format!("({p}, {s})"),
                ("DecimalType", [Val::Num(p)]) => format!("({p})"),
                _ => String::new(),
            };
            return Val::Str(format!("{sql}{detail}"));
        }
        let literal = literal_positions(name);
        match name {
            "col" | "column" => match args.get(0, "col") {
                Some(Val::Str(s)) => Val::Col(column_ref(s)),
                _ => Val::Unknown,
            },
            "lit" => match args.get(0, "col") {
                Some(value) => self.expr_sql(value, true).map_or(Val::Unknown, Val::Col),
                None => Val::Unknown,
            },
            "expr" => args.string(0, "str").map_or(Val::Unknown, Val::Col),
            "when" => {
                let (Some(cond), Some(value)) = (args.get(0, "condition"), args.get(1, "value"))
                else {
                    return Val::Unknown;
                };
                match (self.expr_sql(cond, true), self.expr_sql(value, true)) {
                    (Some(c), Some(v)) => Val::Case(Rc::new(Case {
                        branches: vec![(c, v)],
                        other: None,
                    })),
                    _ => Val::Unknown,
                }
            }
            "broadcast" | "expr_frame" => args.pos.first().cloned().unwrap_or(Val::Unknown),
            "countDistinct" | "count_distinct" => Val::Col(format!(
                "COUNT(DISTINCT {})",
                self.join_args(&args.pos, &[])
            )),
            "sumDistinct" | "sum_distinct" => {
                Val::Col(format!("SUM(DISTINCT {})", self.join_args(&args.pos, &[])))
            }
            "count" => match args.pos.first() {
                Some(Val::Str(s)) if s == "*" => Val::Col("COUNT(*)".into()),
                _ => Val::Col(format!("COUNT({})", self.join_args(&args.pos, &[]))),
            },
            "mean" => Val::Col(format!("AVG({})", self.join_args(&args.pos, &[]))),
            "create_map" => Val::Col(format!("MAP({})", self.join_args(&args.pos, &[]))),
            "asc" | "desc" => {
                let inner = self.join_args(&args.pos, &[]);
                Val::Col(format!("{inner} {}", name.to_ascii_uppercase()))
            }
            "udf" | "pandas_udf" | "udtf" => Val::Udf(String::new()),
            _ => {
                let mut values = args.pos.clone();
                for (key, value) in &args.kw {
                    if !matches!(key.as_str(), "ignorenulls" | "asc") {
                        values.push(value.clone());
                    }
                }
                let _ = at;
                let inner = self.join_args(&values, literal);
                Val::Col(format!("{name}({inner})"))
            }
        }
    }

    fn column_method(&mut self, base: Val<'a>, name: &str, args: &Args<'a>, at: usize) -> Val<'a> {
        // `when(...)` and `otherwise(...)` extend a CASE.
        if let Val::Case(case) = &base {
            match name {
                "when" => {
                    let (Some(c), Some(v)) = (args.get(0, "condition"), args.get(1, "value"))
                    else {
                        return Val::Unknown;
                    };
                    return match (self.expr_sql(c, true), self.expr_sql(v, true)) {
                        (Some(c), Some(v)) => {
                            let mut next = (**case).clone();
                            next.branches.push((c, v));
                            Val::Case(Rc::new(next))
                        }
                        _ => Val::Unknown,
                    };
                }
                "otherwise" => {
                    let mut next = (**case).clone();
                    next.other = args.get(0, "value").and_then(|v| self.expr_sql(v, true));
                    return Val::Col(render_case(&next));
                }
                _ => {}
            }
        }
        let Some(inner) = (match &base {
            Val::Str(_) => None,
            other => self.expr_sql(other, true),
        }) else {
            return Val::Unknown;
        };
        let other = |index: usize, key: &str, this: &Self| -> Option<String> {
            args.get(index, key).and_then(|v| this.expr_sql(v, true))
        };
        match name {
            "alias" | "name" => match args.string(0, "alias") {
                Some(label) => Val::Named(inner, label),
                None => Val::Unknown,
            },
            "cast" | "astype" | "try_cast" => match args.get(0, "dataType") {
                Some(Val::Str(kind)) if !kind.contains([';', '\'', '"']) => {
                    let cast = format!("CAST({inner} AS {kind})");
                    // Spark keeps the name of a column that is cast.
                    match output_name(&strip_markers(&inner)) {
                        Some(label) => Val::Named(cast, label),
                        None => Val::Col(cast),
                    }
                }
                _ => Val::Unknown,
            },
            "isNull" => Val::Col(format!("({inner} IS NULL)")),
            "isNotNull" => Val::Col(format!("({inner} IS NOT NULL)")),
            "isNaN" => Val::Col(format!("isnan({inner})")),
            "isin" => {
                let list = self.join_args(&args.pos, &[0]);
                Val::Col(format!("({inner} IN ({list}))"))
            }
            "between" => match (other(0, "lowerBound", self), other(1, "upperBound", self)) {
                (Some(a), Some(b)) => Val::Col(format!("({inner} BETWEEN {a} AND {b})")),
                _ => Val::Unknown,
            },
            "like" | "rlike" | "ilike" => match other(0, "other", self) {
                Some(p) => Val::Col(format!("({inner} {} {p})", name.to_ascii_uppercase())),
                None => Val::Unknown,
            },
            "contains" | "startswith" | "endswith" => match other(0, "other", self) {
                Some(p) => Val::Col(format!("{name}({inner}, {p})")),
                None => Val::Unknown,
            },
            "substr" => {
                let rest = self.join_args(&args.pos, &[]);
                Val::Col(format!("substr({inner}, {rest})"))
            }
            "getItem" | "getField" => match args.get(0, "key") {
                Some(Val::Str(key)) => Val::Col(format!("{inner}.{}", column_ref(key))),
                Some(Val::Num(n)) => Val::Col(format!("{inner}[{n}]")),
                _ => Val::Unknown,
            },
            "asc" | "desc" | "asc_nulls_first" | "asc_nulls_last" | "desc_nulls_first"
            | "desc_nulls_last" => {
                let suffix = name.to_ascii_uppercase().replace('_', " ");
                Val::Col(format!("{inner} {suffix}"))
            }
            "eqNullSafe" => match other(0, "other", self) {
                Some(p) => Val::Col(format!("({inner} <=> {p})")),
                None => Val::Unknown,
            },
            "bitwiseAND" | "bitwiseOR" | "bitwiseXOR" => match other(0, "other", self) {
                Some(p) => {
                    let symbol = match name {
                        "bitwiseAND" => "&",
                        "bitwiseOR" => "|",
                        _ => "^",
                    };
                    Val::Col(format!("({inner} {symbol} {p})"))
                }
                None => Val::Unknown,
            },
            "over" => match args.get(0, "window") {
                Some(Val::Window(window)) => {
                    Val::Col(format!("{inner} OVER ({})", render_window(window)))
                }
                _ => {
                    self.problem(
                        at,
                        "a window that is not read: the column is computed over all rows",
                    );
                    Val::Col(format!("{inner} OVER ()"))
                }
            },
            _ => {
                // A method of the column that is not known keeps the column, so a lineage that
                // runs through it is kept.
                self.problem(at, &format!("the column method {name} is not read"));
                Val::Unknown
            }
        }
    }

    fn window_method(&mut self, window: &Window, name: &str, args: &Args<'a>) -> Val<'a> {
        let mut next = window.clone();
        let items = |this: &Self| -> Vec<String> {
            args.pos
                .iter()
                .flat_map(|v| match v {
                    Val::List(items) => items.clone(),
                    other => vec![other.clone()],
                })
                .filter_map(|v| this.expr_sql(&v, false))
                .collect()
        };
        match name {
            "partitionBy" => next.partition = items(self),
            "orderBy" => next.order = items(self),
            "rowsBetween" | "rangeBetween" => {
                let bound = |value: Option<&Val<'a>>| -> Option<String> {
                    Some(match value? {
                        Val::Str(s) => s.clone(),
                        Val::Num(n) => match n.parse::<i64>().ok()? {
                            0 => "CURRENT ROW".to_owned(),
                            k if k < 0 => format!("{} PRECEDING", -k),
                            k => format!("{k} FOLLOWING"),
                        },
                        _ => return None,
                    })
                };
                if let (Some(start), Some(end)) = (bound(args.pos.first()), bound(args.pos.get(1)))
                {
                    let unit = if name == "rowsBetween" {
                        "ROWS"
                    } else {
                        "RANGE"
                    };
                    next.frame = Some(format!("{unit} BETWEEN {start} AND {end}"));
                }
            }
            _ => {}
        }
        Val::Window(Rc::new(next))
    }

    fn pipeline_function(&mut self, name: &str, call: &'a ExprCall, at: usize) -> Val<'a> {
        let args = self.args(call);
        match name {
            "read" | "read_stream" => match args.string(0, "name") {
                Some(table) => Val::Frame(Rc::new(self.relation(&table))),
                None => {
                    self.problem(at, "a dataset whose name is built at run time is not read");
                    Val::Unknown
                }
            },
            "apply_changes" | "create_auto_cdc_flow" => {
                self.change_feed(name, &args, at);
                Val::Unknown
            }
            "apply_changes_from_snapshot" | "create_auto_cdc_from_snapshot_flow" => {
                self.problem(at, &format!("{name}: a snapshot comparison is not read"));
                Val::Unknown
            }
            _ => Val::Unknown,
        }
    }

    /// `dlt.apply_changes(target=, source=, keys=, sequence_by=, ...)` as the statement it is.
    fn change_feed(&mut self, name: &str, args: &Args<'a>, at: usize) {
        let names = |value: Option<&Val<'a>>| -> Option<Vec<String>> {
            match value? {
                Val::List(items) => items
                    .iter()
                    .map(|i| match i {
                        Val::Str(s) => Some(column_ref(s)),
                        Val::Col(c) => Some(c.clone()),
                        _ => None,
                    })
                    .collect(),
                _ => None,
            }
        };
        let (Some(target), Some(source)) = (args.string(0, "target"), args.string(1, "source"))
        else {
            self.problem(
                at,
                &format!("{name}: its target or source is built at run time"),
            );
            return;
        };
        let columns = match (
            args.get(8, "column_list"),
            args.get(9, "except_column_list"),
        ) {
            (None, None) => Columns::All,
            (Some(list), _) => match names(Some(list)) {
                Some(list) => Columns::Only(list),
                None => {
                    self.problem(at, &format!("{name}: its column list is built at run time"));
                    return;
                }
            },
            (None, Some(list)) => match names(Some(list)) {
                Some(list) => Columns::Except(list),
                None => {
                    self.problem(at, &format!("{name}: its column list is built at run time"));
                    return;
                }
            },
        };
        let scd_type = match args.get(10, "stored_as_scd_type") {
            None | Some(Val::None) => 1,
            Some(Val::Num(n)) | Some(Val::Str(n)) => n.parse().unwrap_or(0),
            Some(_) => 0,
        };
        if scd_type != 1 && scd_type != 2 {
            self.problem(
                at,
                &format!("{name}: the kind of history it keeps is not read"),
            );
            return;
        }
        let sequence = match args.get(3, "sequence_by") {
            Some(Val::Str(s)) => Some(column_ref(s)),
            Some(Val::Col(c)) => Some(c.clone()),
            _ => None,
        };
        let keys = names(args.get(2, "keys")).unwrap_or_default();
        let target = self.dataset_name(&target);
        let source = self.dataset_name(&source);
        match change_sql(&target, &source, &columns, scd_type, sequence.as_deref()) {
            Ok(sql) => {
                self.emit(at, sql);
                self.job.feeds.push(Feed {
                    line: at,
                    target,
                    source,
                    keys,
                    sequence,
                    scd_type,
                });
            }
            Err(reason) => self.problem(at, &format!("{name}: {reason}")),
        }
    }

    fn session_method(&mut self, name: &str, call: &'a ExprCall, at: usize) -> Val<'a> {
        match name {
            "sql" => {
                let at = line(self.source, call);
                let extra: Vec<String> = call
                    .arguments
                    .keywords
                    .iter()
                    .filter_map(|k| k.arg.as_ref().map(ToString::to_string))
                    .filter(|k| k != "sqlQuery" && k != "args")
                    .collect();
                if !extra.is_empty() {
                    self.problem(
                        at,
                        &format!(
                            "spark.sql formats its SQL with keyword arguments ({}), so it is skipped",
                            extra.join(", ")
                        ),
                    );
                    self.args(call);
                    return Val::Unknown;
                }
                let argument = call.arguments.args.first().or_else(|| {
                    call.arguments
                        .keywords
                        .iter()
                        .find(|k| k.arg.as_ref().is_some_and(|a| a.as_str() == "sqlQuery"))
                        .map(|k| &k.value)
                });
                let value = argument.map(|a| self.eval(a));
                let Some(Val::Str(sql)) = value else {
                    self.problem(at, "spark.sql with SQL built at run time is skipped");
                    return Val::Unknown;
                };
                let sql = if self.pipeline {
                    plain_query(&sql)
                } else {
                    sql
                };
                if let Some(view) = temp_view(&sql) {
                    match view.name {
                        Some(name) => {
                            self.define_text_view(at, &name, &view.query, view.columns);
                        }
                        None => self.problem(at, "a temporary view with this name is not read"),
                    }
                    return Val::Unknown;
                }
                self.emit(at, sql.clone());
                let trimmed = sql.trim().trim_end_matches(';').trim();
                let head = trimmed
                    .trim_start_matches('(')
                    .split_whitespace()
                    .next()
                    .unwrap_or("")
                    .to_ascii_uppercase();
                if matches!(
                    head.as_str(),
                    "SELECT" | "WITH" | "FROM" | "VALUES" | "TABLE"
                ) {
                    // A comment on the last line would take the bracket with it.
                    Val::Frame(Rc::new(Frame::subquery(format!("{trimmed}\n"), None)))
                } else {
                    Val::Unknown
                }
            }
            "table" => {
                let args = self.args(call);
                match args.string(0, "tableName") {
                    Some(table) if valid_table(&table) => {
                        Val::Frame(Rc::new(self.relation(&table)))
                    }
                    _ => {
                        self.problem(at, "a table whose name is built at run time is not read");
                        Val::Unknown
                    }
                }
            }
            _ => {
                self.args(call);
                Val::Unknown
            }
        }
    }

    fn reader_method(
        &mut self,
        format: &Option<String>,
        name: &str,
        call: &'a ExprCall,
        at: usize,
    ) -> Val<'a> {
        let args = self.args(call);
        match name {
            "format" => Val::Reader(Rc::new(args.string(0, "source"))),
            "option" | "options" | "schema" => Val::Reader(Rc::new(format.clone())),
            "table" => match args.string(0, "tableName") {
                Some(table) if valid_table(&table) => Val::Frame(Rc::new(self.relation(&table))),
                _ => {
                    self.problem(at, "a table whose name is built at run time is not read");
                    Val::Unknown
                }
            },
            "load" | "parquet" | "csv" | "json" | "orc" | "text" | "avro" | "delta" => {
                match args.get(0, "path") {
                    Some(Val::Str(path)) => Val::Frame(Rc::new(Frame::table(&path_relation(path)))),
                    Some(Val::List(items)) if items.len() == 1 => match &items[0] {
                        Val::Str(path) => Val::Frame(Rc::new(Frame::table(&path_relation(path)))),
                        _ => Val::Unknown,
                    },
                    _ => {
                        self.problem(at, "a path built at run time is not read");
                        Val::Unknown
                    }
                }
            }
            _ => Val::Unknown,
        }
    }

    fn writer_method(
        &mut self,
        writer: &Writer,
        name: &str,
        call: &'a ExprCall,
        at: usize,
    ) -> Val<'a> {
        let args = self.args(call);
        let mut next = writer.clone();
        let Some(frame) = writer.frame.clone() else {
            return match name {
                "mode" | "format" | "option" | "options" | "partitionBy" | "bucketBy"
                | "sortBy" | "clusterBy" | "using" | "partitionedBy" | "tableProperty"
                | "trigger" | "outputMode" | "queryName" | "withColumn" => {
                    Val::Writer(Rc::new(next))
                }
                "create"
                | "createOrReplace"
                | "replace"
                | "append"
                | "overwrite"
                | "overwritePartitions"
                | "saveAsTable"
                | "toTable"
                | "table"
                | "insertInto"
                | "save"
                | "start"
                | "parquet"
                | "csv"
                | "json"
                | "orc"
                | "text"
                | "avro"
                | "delta"
                | "foreachBatch" => {
                    // The reason the DataFrame is unknown may already have been given.
                    let prefix = format!("{}:{at}: ", self.path);
                    if !self.job.problems.iter().any(|p| p.starts_with(&prefix)) {
                        self.problem(at, "a write of a DataFrame that is not read");
                    }
                    Val::Unknown
                }
                _ => Val::Unknown,
            };
        };
        match name {
            "mode" => {
                next.mode = args
                    .string(0, "saveMode")
                    .unwrap_or_default()
                    .to_ascii_lowercase();
                Val::Writer(Rc::new(next))
            }
            "format" | "option" | "options" | "partitionBy" | "bucketBy" | "sortBy"
            | "clusterBy" | "using" | "partitionedBy" | "tableProperty" | "trigger"
            | "outputMode" | "queryName" | "withColumn" => Val::Writer(Rc::new(next)),
            "create"
            | "createOrReplace"
            | "replace"
            | "append"
            | "overwrite"
            | "overwritePartitions"
                if writer.table.is_some() =>
            {
                let mode = match name {
                    "append" => "append",
                    "overwrite" | "overwritePartitions" => "insert overwrite",
                    _ => "",
                };
                self.write(at, &frame, writer.table.clone(), mode, false);
                Val::Unknown
            }
            "saveAsTable" | "toTable" | "table" => {
                let target = args
                    .string(0, "name")
                    .or_else(|| args.string(0, "tableName"));
                if let Some(mode) = self.write_mode(&args, 2, writer, at) {
                    self.write(at, &frame, target, &mode, false);
                }
                Val::Unknown
            }
            "insertInto" => {
                let overwrite = matches!(args.get(1, "overwrite"), Some(Val::Bool(true)))
                    || writer.mode == "overwrite";
                let target = args.string(0, "tableName");
                self.problem(
                    at,
                    "insertInto matches columns by position, so only the tables it reads and writes are recorded, not its columns",
                );
                self.write(
                    at,
                    &frame,
                    target,
                    if overwrite {
                        "insert overwrite"
                    } else {
                        "append"
                    },
                    true,
                );
                Val::Unknown
            }
            "save" | "start" | "parquet" | "csv" | "json" | "orc" | "text" | "avro" | "delta" => {
                match args.string(0, "path") {
                    Some(path) => {
                        let target = path_relation(&path);
                        let index = if name == "save" { 2 } else { 1 };
                        if let Some(mode) = self.write_mode(&args, index, writer, at) {
                            self.write(at, &frame, Some(target), &mode, false);
                        }
                    }
                    None if name == "start" => {}
                    None => self.problem(at, "a write to a path that is not a literal is not read"),
                }
                Val::Unknown
            }
            "foreachBatch" => {
                if let Some(function) = args.pos.first().cloned() {
                    let batch = Val::Frame(Rc::new(frame));
                    match function {
                        Val::Function(closure) => {
                            self.run_function(&closure, &[batch, Val::Unknown], &[]);
                        }
                        Val::Lambda(lambda, around) => {
                            self.run_lambda(lambda, &around, &[batch, Val::Unknown]);
                        }
                        _ => {}
                    }
                }
                Val::Unknown
            }
            _ => Val::Unknown,
        }
    }

    /// The mode a write is made in: the writer's, or the one given to the write itself. `None`
    /// where it is given and not known, which can be an append.
    fn write_mode(
        &mut self,
        args: &Args<'a>,
        index: usize,
        writer: &Writer,
        at: usize,
    ) -> Option<String> {
        match args.get(index, "mode") {
            None | Some(Val::None) => Some(writer.mode.clone()),
            Some(Val::Str(mode)) => Some(mode.to_ascii_lowercase()),
            Some(_) => {
                self.problem(at, "a write whose mode is built at run time is not read");
                None
            }
        }
    }

    fn write(
        &mut self,
        at: usize,
        frame: &Frame,
        target: Option<String>,
        mode: &str,
        positional: bool,
    ) {
        let Some(target) = target.filter(|t| valid_table(t)) else {
            self.problem(
                at,
                "a write to a table whose name is built at run time is not read",
            );
            return;
        };
        if !frame.ordered && !positional {
            self.problem(
                at,
                &format!(
                    "the column order of {target} is not known here, so what reads it by position is not followed"
                ),
            );
        }
        let query = frame.query();
        let sql = match (mode, positional) {
            ("append", _) => format!("INSERT INTO {target} {query}"),
            ("insert overwrite", _) => format!("INSERT OVERWRITE TABLE {target} {query}"),
            (_, true) => format!("INSERT INTO {target} {query}"),
            _ => format!("CREATE TABLE {target} AS {query}"),
        };
        // A write by position is not mapped by name: only its tables are recorded.
        self.emit_as(at, sql, positional);
    }

    fn group_method(
        &mut self,
        group: &Group,
        name: &str,
        call: &'a ExprCall,
        at: usize,
    ) -> Val<'a> {
        let args = self.args(call);
        let aggregate = |this: &Self, function: &str, columns: &[Val<'a>]| -> Vec<String> {
            columns
                .iter()
                .filter_map(|c| this.expr_sql(c, false))
                .map(|c| {
                    format!(
                        "{function}({c}) AS {}",
                        alias_name(&format!(
                            "{function_lower}({c})",
                            function_lower = function.to_ascii_lowercase()
                        ))
                    )
                })
                .collect()
        };
        let items: Vec<String> = match name {
            "agg" => {
                let mut items = Vec::new();
                let mut flat = Vec::new();
                for value in &args.pos {
                    match value {
                        Val::Dict(pairs) => {
                            for (column, function) in pairs {
                                if let Val::Str(function) = function {
                                    let function =
                                        if function == "mean" { "avg" } else { function };
                                    items.push(format!(
                                        "{}({}) AS {}",
                                        function.to_ascii_uppercase(),
                                        column_ref(column),
                                        alias_name(&format!("{function}({column})"))
                                    ));
                                }
                            }
                        }
                        Val::List(more) => flat.extend(more.clone()),
                        other => flat.push(other.clone()),
                    }
                }
                // Spark names an aggregate that is not aliased by its text.
                for value in &flat {
                    match (value, self.select_item(value)) {
                        (Val::Col(sql), Some(item))
                            if sql.contains('(') && !sql.to_ascii_lowercase().contains(" as ") =>
                        {
                            match spark_name(sql) {
                                Some(label) => {
                                    items.push(format!("{item} AS {}", alias_name(&label)));
                                }
                                None => items.push(item),
                            }
                        }
                        (_, Some(item)) => items.push(item),
                        _ => {}
                    }
                }
                items
            }
            "count" => vec!["COUNT(*) AS count".to_owned()],
            "sum" | "avg" | "min" | "max" | "mean" => {
                let function = if name == "mean" {
                    "AVG"
                } else {
                    &name.to_ascii_uppercase()
                };
                let columns: Vec<Val<'a>> = args
                    .pos
                    .iter()
                    .flat_map(|v| match v {
                        Val::List(items) => items.clone(),
                        other => vec![other.clone()],
                    })
                    .collect();
                aggregate(self, function, &columns)
            }
            "pivot"
            | "applyInPandas"
            | "applyInPandasWithState"
            | "apply"
            | "transformWithState" => {
                self.problem(at, &format!("groupBy().{name}() is not read"));
                return Val::Unknown;
            }
            _ => return Val::Unknown,
        };
        if items.is_empty() {
            return Val::Unknown;
        }
        let mut select = group.named.clone();
        for item in &items {
            let Some(item) = group.frame.settle(item) else {
                self.problem(at, "a column of another DataFrame is not followed");
                return Val::Unknown;
            };
            select.push(item);
        }
        let by = match group.kind {
            "rollup" => format!("GROUP BY ROLLUP ({})", group.keys.join(", ")),
            "cube" => format!("GROUP BY CUBE ({})", group.keys.join(", ")),
            _ if group.keys.is_empty() => String::new(),
            _ => format!("GROUP BY {}", group.keys.join(", ")),
        };
        let query = format!(
            "SELECT {} FROM {} {by}",
            select.join(", "),
            group.frame.source()
        );
        Val::Frame(Rc::new(Frame::subquery(query.trim().to_owned(), None)))
    }

    /// A select item as SQL, with its alias.
    fn select_item(&self, value: &Val<'a>) -> Option<String> {
        match value {
            Val::Named(sql, label) => Some(format!("{sql} AS {}", alias_name(label))),
            Val::Str(s) => Some(column_ref(s)),
            other => self.expr_sql(other, false),
        }
    }

    fn frame_method(
        &mut self,
        frame: &Frame,
        name: &str,
        call: &'a ExprCall,
        at: usize,
    ) -> Val<'a> {
        let args = self.args(call);
        let flat: Vec<Val<'a>> = args
            .pos
            .iter()
            .flat_map(|v| match v {
                Val::List(items) => items.clone(),
                other => vec![other.clone()],
            })
            .collect();
        let wrap = |query: String, cols: Option<Vec<String>>| -> Val<'a> {
            Val::Frame(Rc::new(Frame::subquery(query, cols)))
        };
        match name {
            "select" => {
                let mut parts = Vec::new();
                let mut names: Option<Vec<String>> = Some(Vec::new());
                let mut keeps_order = true;
                for value in &flat {
                    let Some(item) = self.select_item(value) else {
                        self.problem(at, "a select item that is not read");
                        return Val::Unknown;
                    };
                    let Some(item) = frame.settle(&item) else {
                        self.problem(at, "a column of another DataFrame is not followed");
                        return Val::Unknown;
                    };
                    // An expression that is not aliased is named as Spark names it.
                    let (item, label) = match value {
                        Val::Named(_, label) => (item, Some(label.clone())),
                        Val::Col(_)
                            if item != "*"
                                && !item.ends_with(".*")
                                && output_name(&item).is_none() =>
                        {
                            match spark_name(&item) {
                                Some(label) => {
                                    (format!("{item} AS {}", alias_name(&label)), Some(label))
                                }
                                None => (item, None),
                            }
                        }
                        _ => {
                            let label = output_name(&item);
                            (item, label)
                        }
                    };
                    if item == "*" {
                        keeps_order &= frame.ordered;
                        names = match (names, &frame.cols) {
                            (Some(mut known), Some(more)) => {
                                known.extend(more.iter().cloned());
                                Some(known)
                            }
                            _ => None,
                        };
                    } else if let (Some(known), Some(label)) = (names.as_mut(), label) {
                        known.push(label);
                    } else {
                        names = None;
                    }
                    parts.push(item);
                }
                if parts.is_empty() {
                    return Val::Unknown;
                }
                let mut next = Frame::subquery(
                    format!("SELECT {} FROM {}", parts.join(", "), frame.source()),
                    names,
                );
                next.ordered = keeps_order;
                Val::Frame(Rc::new(next))
            }
            "selectExpr" => {
                let parts: Vec<String> = flat
                    .iter()
                    .filter_map(|v| {
                        if let Val::Str(s) = v {
                            Some(s.clone())
                        } else {
                            None
                        }
                    })
                    .collect();
                if parts.is_empty() || parts.len() != flat.len() {
                    self.problem(
                        at,
                        "a selectExpr whose text is built at run time is not read",
                    );
                    return Val::Unknown;
                }
                wrap(
                    format!("SELECT {} FROM {}", parts.join(", "), frame.source()),
                    None,
                )
            }
            "filter" | "where" => {
                let condition = match args.get(0, "condition") {
                    Some(Val::Str(raw)) => Some(raw.clone()),
                    Some(value) => self.expr_sql(value, true),
                    None => None,
                };
                match condition {
                    Some(condition) => {
                        let Some(condition) = frame.settle(&condition) else {
                            self.problem(at, "a column of another DataFrame is not followed");
                            return Val::Unknown;
                        };
                        let mut next = frame.clone();
                        next.filters.push(format!("({condition})"));
                        next.label = None;
                        Val::Frame(Rc::new(next))
                    }
                    None => {
                        self.problem(at, "a filter that is not read");
                        Val::Unknown
                    }
                }
            }
            "withColumn" => {
                let (Some(Val::Str(column)), Some(value)) =
                    (args.get(0, "colName"), args.get(1, "col"))
                else {
                    self.problem(at, "withColumn with a name built at run time is not read");
                    return Val::Unknown;
                };
                let Some(expression) = self.expr_sql(value, true) else {
                    self.problem(
                        at,
                        &format!("withColumn {column}: the expression is not read"),
                    );
                    return Val::Unknown;
                };
                let Some(expression) = frame.settle(&expression) else {
                    self.problem(at, "a column of another DataFrame is not followed");
                    return Val::Unknown;
                };
                self.with_columns(frame, vec![(column.clone(), expression)])
            }
            "withColumns" => match args.get(0, "colsMap") {
                Some(Val::Dict(items)) => {
                    let mut pairs = Vec::new();
                    for (column, value) in items {
                        match self
                            .expr_sql(value, true)
                            .and_then(|sql| frame.settle(&sql))
                        {
                            Some(sql) => pairs.push((column.clone(), sql)),
                            None => {
                                self.problem(
                                    at,
                                    &format!("withColumns {column}: the expression is not read"),
                                );
                                return Val::Unknown;
                            }
                        }
                    }
                    self.with_columns(frame, pairs)
                }
                _ => Val::Unknown,
            },
            "withColumnRenamed" | "withColumnsRenamed" => {
                let pairs: Vec<(String, String)> =
                    match (name, args.get(0, "existing"), args.get(1, "new")) {
                        ("withColumnRenamed", Some(Val::Str(a)), Some(Val::Str(b))) => {
                            vec![(a.clone(), b.clone())]
                        }
                        ("withColumnsRenamed", Some(Val::Dict(items)), _) => items
                            .iter()
                            .filter_map(|(k, v)| {
                                if let Val::Str(s) = v {
                                    Some((k.clone(), s.clone()))
                                } else {
                                    None
                                }
                            })
                            .collect(),
                        _ => Vec::new(),
                    };
                if pairs.is_empty() {
                    return Val::Unknown;
                }
                self.rename(frame, &pairs)
            }
            "drop" => {
                let mut dropped: Vec<String> = Vec::new();
                for value in &flat {
                    match value {
                        Val::Str(name) => dropped.push(name.clone()),
                        // A column of this DataFrame, named plainly.
                        Val::Col(sql) if frame.settle(sql).as_deref().is_some_and(is_plain) => {
                            dropped.push(frame.settle(sql).unwrap_or_default());
                        }
                        _ => {
                            self.problem(at, "a column dropped by an expression is not read");
                            return Val::Unknown;
                        }
                    }
                }
                if dropped.is_empty() {
                    return Val::Frame(Rc::new(frame.clone()));
                }
                match &frame.cols {
                    Some(cols) => {
                        let keep: Vec<String> = cols
                            .iter()
                            .filter(|c| !dropped.iter().any(|d| d.eq_ignore_ascii_case(c)))
                            .cloned()
                            .collect();
                        let list = keep
                            .iter()
                            .map(|c| alias_name(c))
                            .collect::<Vec<_>>()
                            .join(", ");
                        wrap(format!("SELECT {list} FROM {}", frame.source()), Some(keep))
                    }
                    None => {
                        let list = dropped
                            .iter()
                            .map(|c| column_ref(c))
                            .collect::<Vec<_>>()
                            .join(", ");
                        let mut next = Frame::subquery(
                            format!("SELECT * EXCEPT ({list}) FROM {}", frame.source()),
                            None,
                        );
                        next.ordered = frame.ordered;
                        Val::Frame(Rc::new(next))
                    }
                }
            }
            "toDF" => {
                let names: Vec<String> = flat
                    .iter()
                    .filter_map(|v| {
                        if let Val::Str(s) = v {
                            Some(s.clone())
                        } else {
                            None
                        }
                    })
                    .collect();
                match &frame.cols {
                    Some(cols) if cols.len() == names.len() => {
                        let list = cols
                            .iter()
                            .zip(&names)
                            .map(|(old, new)| format!("{} AS {}", alias_name(old), alias_name(new)))
                            .collect::<Vec<_>>()
                            .join(", ");
                        wrap(
                            format!("SELECT {list} FROM {}", frame.source()),
                            Some(names),
                        )
                    }
                    _ => {
                        self.problem(
                            at,
                            "toDF renames columns by position, which are not known here",
                        );
                        Val::Unknown
                    }
                }
            }
            "alias" => match args.string(0, "alias") {
                Some(alias) if is_simple(&alias) => {
                    let mut next =
                        Frame::of(format!("({}) AS {}", frame.query(), qualifier_sql(&alias)));
                    next.cols = frame.cols.clone();
                    next.ordered = frame.ordered;
                    next.quals = vec![alias.clone()];
                    next.alias = Some(alias);
                    Val::Frame(Rc::new(next))
                }
                _ => Val::Unknown,
            },
            "join" => self.join(frame, &args, at),
            "crossJoin" => match args.pos.first() {
                Some(Val::Frame(other)) => {
                    let (left, lq) = frame.side("l", &[]);
                    let (right, rq) = other.side("r", std::slice::from_ref(&lq));
                    let mut next = Frame::of(format!("{left} CROSS JOIN {right}"));
                    next.quals = vec![lq, rq];
                    next.depth = frame.depth.max(other.depth);
                    next.ordered = frame.ordered && other.ordered;
                    Val::Frame(Rc::new(next))
                }
                _ => Val::Unknown,
            },
            "union" | "unionAll" | "unionByName" | "intersect" | "intersectAll" | "subtract"
            | "exceptAll" => {
                let Some(Val::Frame(other)) = args.pos.first() else {
                    return Val::Unknown;
                };
                let operator = match name {
                    "intersect" => "INTERSECT",
                    "intersectAll" => "INTERSECT ALL",
                    "subtract" => "EXCEPT",
                    "exceptAll" => "EXCEPT ALL",
                    _ => "UNION ALL",
                };
                if name == "unionByName" {
                    // Matched by name: written in the order of this DataFrame's columns.
                    let allow_missing = matches!(
                        args.get(1, "allowMissingColumns"),
                        Some(Val::Bool(true)) | Some(Val::Unknown)
                    );
                    let (Some(mine), Some(theirs)) = (&frame.cols, &other.cols) else {
                        self.problem(
                            at,
                            "unionByName over columns that are not known is not read",
                        );
                        return Val::Unknown;
                    };
                    let mut a: Vec<&String> = mine.iter().collect();
                    let mut b: Vec<&String> = theirs.iter().collect();
                    a.sort();
                    b.sort();
                    if allow_missing || a != b {
                        self.problem(at, "unionByName over different columns is not read");
                        return Val::Unknown;
                    }
                    let list = mine
                        .iter()
                        .map(|c| alias_name(c))
                        .collect::<Vec<_>>()
                        .join(", ");
                    return wrap(
                        format!(
                            "{} {operator} SELECT {list} FROM {}",
                            frame.query(),
                            other.source()
                        ),
                        frame.cols.clone(),
                    );
                }
                if !frame.ordered || !other.ordered {
                    self.problem(
                        at,
                        &format!("{name} matches columns by position, which are not known here"),
                    );
                    return Val::Unknown;
                }
                let mut next = Frame::subquery(
                    format!("{} {operator} {}", frame.query(), other.query()),
                    frame.cols.clone(),
                );
                next.depth = frame.depth.max(other.depth);
                Val::Frame(Rc::new(next))
            }
            "distinct" | "dropDuplicates" | "drop_duplicates" | "dropDuplicatesWithinWatermark" => {
                let mut next = Frame::subquery(
                    format!("SELECT DISTINCT * FROM {}", frame.source()),
                    frame.cols.clone(),
                );
                next.ordered = frame.ordered;
                Val::Frame(Rc::new(next))
            }
            "groupBy" | "groupby" | "rollup" | "cube" => {
                let mut keys: Vec<String> = Vec::new();
                let mut named: Vec<String> = Vec::new();
                for value in &flat {
                    let key = self.expr_sql(value, false).and_then(|k| frame.settle(&k));
                    let Some(key) = key else {
                        self.problem(at, "a grouping column that is not read");
                        return Val::Unknown;
                    };
                    named.push(match value {
                        Val::Named(_, label) => format!("{key} AS {}", alias_name(label)),
                        _ => key.clone(),
                    });
                    keys.push(key);
                }
                let kind = match name {
                    "rollup" => "rollup",
                    "cube" => "cube",
                    _ => "group",
                };
                Val::Group(Rc::new(Group {
                    frame: frame.clone(),
                    keys,
                    named,
                    kind,
                }))
            }
            "agg" => {
                let group = Group {
                    frame: frame.clone(),
                    keys: Vec::new(),
                    named: Vec::new(),
                    kind: "group",
                };
                self.group_method(&group, "agg", call, at)
            }
            "transform" => match args.pos.first().cloned() {
                Some(Val::Function(closure)) => {
                    let given = Val::Frame(Rc::new(frame.clone()));
                    self.run_function(&closure, &[given], &[])
                        .unwrap_or(Val::Unknown)
                }
                Some(Val::Lambda(lambda, around)) => {
                    let given = Val::Frame(Rc::new(frame.clone()));
                    self.run_lambda(lambda, &around, &[given])
                }
                _ => Val::Unknown,
            },
            "createOrReplaceTempView"
            | "createTempView"
            | "createOrReplaceGlobalTempView"
            | "createGlobalTempView"
            | "registerTempTable" => {
                let global = name.contains("Global");
                match args.string(0, "name").filter(|v| is_simple(v)) {
                    Some(view) => {
                        let key = if global {
                            format!("global_temp.{}", view.to_ascii_lowercase())
                        } else {
                            view.to_ascii_lowercase()
                        };
                        self.define_view(at, &key, frame);
                    }
                    None => self.problem(at, "a temporary view with this name is not read"),
                }
                Val::Unknown
            }
            "writeTo" => match args.string(0, "table") {
                Some(table) => Val::Writer(Rc::new(Writer {
                    frame: Some(frame.clone()),
                    table: Some(table),
                    ..Writer::default()
                })),
                None => Val::Unknown,
            },
            "orderBy"
            | "sort"
            | "sortWithinPartitions"
            | "limit"
            | "sample"
            | "cache"
            | "persist"
            | "unpersist"
            | "repartition"
            | "coalesce"
            | "checkpoint"
            | "localCheckpoint"
            | "hint"
            | "withWatermark"
            | "dropna"
            | "fillna"
            | "replace"
            | "repartitionByRange"
            | "offset"
            | "tail"
            | "withMetadata"
            | "alias_"
            | "fill"
            | "describe_" => Val::Frame(Rc::new(frame.clone())),
            "show" | "display" | "count" | "collect" | "take" | "head" | "first"
            | "printSchema" | "explain" | "toPandas" | "isEmpty" | "describe" | "summary"
            | "foreach" | "foreachPartition" | "toLocalIterator" | "limit_" | "toJSON"
            | "unionByName_" => Val::Unknown,
            "pivot" | "unpivot" | "melt" | "mapInPandas" | "mapInArrow" | "groupByKey"
            | "applyInPandas" | "flatMap" | "map" | "rdd" => {
                self.problem(at, &format!("the DataFrame method {name} is not read"));
                Val::Unknown
            }
            _ => Val::Unknown,
        }
    }

    /// `withColumn` calls one after another make one select, so that a long chain of them is not
    /// a long nest of queries, as long as none reads a column an earlier one made or replaced.
    fn with_columns(&mut self, frame: &Frame, pairs: Vec<(String, String)>) -> Val<'a> {
        let folded = frame
            .fold
            .as_ref()
            .filter(|fold| frame.filters.is_empty() && !fold_reads(&fold.pairs, &pairs));
        let (base, all) = match folded {
            Some(fold) => {
                let mut all = fold.pairs.clone();
                all.extend(pairs);
                (fold.base.clone(), all)
            }
            None => (frame.clone(), pairs),
        };
        let kept = folded.is_some();
        let made = self.with_columns_over(&base, all.clone());
        match made {
            Val::Frame(mut next) => {
                let target = Rc::make_mut(&mut next);
                if kept {
                    target.depth = base.depth + 1;
                    target.exact_depth = true;
                }
                target.fold = Some(Rc::new(Fold { base, pairs: all }));
                Val::Frame(next)
            }
            other => other,
        }
    }

    fn with_columns_over(&mut self, frame: &Frame, pairs: Vec<(String, String)>) -> Val<'a> {
        let wrap = |query: String, cols: Option<Vec<String>>| {
            Val::Frame(Rc::new(Frame::subquery(query, cols)))
        };
        match &frame.cols {
            Some(cols) => {
                let mut items: Vec<String> = Vec::new();
                let mut names: Vec<String> = Vec::new();
                for existing in cols {
                    // Spark matches column names without regard to case.
                    match pairs.iter().find(|(n, _)| n.eq_ignore_ascii_case(existing)) {
                        Some((n, e)) => {
                            items.push(format!("{e} AS {}", alias_name(n)));
                            names.push(n.clone());
                        }
                        None => {
                            items.push(alias_name(existing));
                            names.push(existing.clone());
                        }
                    }
                }
                for (n, e) in &pairs {
                    if !cols.iter().any(|c| c.eq_ignore_ascii_case(n)) {
                        items.push(format!("{e} AS {}", alias_name(n)));
                        names.push(n.clone());
                    }
                }
                wrap(
                    format!("SELECT {} FROM {}", items.join(", "), frame.source()),
                    Some(names),
                )
            }
            None => {
                // A column that exists is replaced where it stands in Spark; the star leaves it out
                // and it is added after, so the order of the columns is no longer the DataFrame's.
                let added: Vec<String> = pairs
                    .iter()
                    .map(|(n, e)| format!("{e} AS {}", alias_name(n)))
                    .collect();
                let except: Vec<String> = pairs.iter().map(|(n, _)| column_ref(n)).collect();
                let mut next = Frame::subquery(
                    format!(
                        "SELECT * EXCEPT ({}), {} FROM {}",
                        except.join(", "),
                        added.join(", "),
                        frame.source()
                    ),
                    None,
                );
                next.ordered = false;
                Val::Frame(Rc::new(next))
            }
        }
    }

    fn rename(&mut self, frame: &Frame, pairs: &[(String, String)]) -> Val<'a> {
        match &frame.cols {
            Some(cols) => {
                let names: Vec<String> = cols
                    .iter()
                    .map(|c| {
                        pairs
                            .iter()
                            .find(|(old, _)| old.eq_ignore_ascii_case(c))
                            .map_or(c.clone(), |(_, new)| new.clone())
                    })
                    .collect();
                let list = cols
                    .iter()
                    .zip(&names)
                    .map(|(old, new)| {
                        if old == new {
                            alias_name(old)
                        } else {
                            format!("{} AS {}", alias_name(old), alias_name(new))
                        }
                    })
                    .collect::<Vec<_>>()
                    .join(", ");
                Val::Frame(Rc::new(Frame::subquery(
                    format!("SELECT {list} FROM {}", frame.source()),
                    Some(names),
                )))
            }
            None => {
                let except = pairs
                    .iter()
                    .map(|(old, _)| column_ref(old))
                    .collect::<Vec<_>>()
                    .join(", ");
                let renamed = pairs
                    .iter()
                    .map(|(old, new)| format!("{} AS {}", column_ref(old), alias_name(new)))
                    .collect::<Vec<_>>()
                    .join(", ");
                let mut next = Frame::subquery(
                    format!(
                        "SELECT * EXCEPT ({except}), {renamed} FROM {}",
                        frame.source()
                    ),
                    None,
                );
                next.ordered = false;
                Val::Frame(Rc::new(next))
            }
        }
    }

    fn join(&mut self, frame: &Frame, args: &Args<'a>, at: usize) -> Val<'a> {
        let Some(Val::Frame(other)) = args.get(0, "other") else {
            self.problem(at, "a join with a DataFrame that is not read");
            return Val::Unknown;
        };
        let how = args
            .string(2, "how")
            .unwrap_or_else(|| "inner".to_owned())
            .to_ascii_lowercase();
        let kind = match how.replace('_', "").as_str() {
            "inner" => "INNER JOIN",
            "left" | "leftouter" => "LEFT JOIN",
            "right" | "rightouter" => "RIGHT JOIN",
            "outer" | "full" | "fullouter" => "FULL OUTER JOIN",
            "cross" => "CROSS JOIN",
            "semi" | "leftsemi" => "LEFT SEMI JOIN",
            "anti" | "leftanti" => "LEFT ANTI JOIN",
            _ => {
                self.problem(at, &format!("the join type {how} is not read"));
                return Val::Unknown;
            }
        };
        let (left, lq) = frame.side("l", &[]);
        let (right, rq) = other.side("r", std::slice::from_ref(&lq));
        let condition = match args.get(1, "on") {
            Some(Val::Str(name)) => Some(format!("USING ({})", column_ref(name))),
            Some(Val::List(items)) if items.iter().all(|i| matches!(i, Val::Str(_))) => {
                let names: Vec<String> = items
                    .iter()
                    .filter_map(|i| {
                        if let Val::Str(s) = i {
                            Some(column_ref(s))
                        } else {
                            None
                        }
                    })
                    .collect();
                Some(format!("USING ({})", names.join(", ")))
            }
            Some(Val::List(items)) => {
                let parts: Vec<String> = items
                    .iter()
                    .filter_map(|i| self.expr_sql(i, true))
                    .collect();
                Some(format!("ON {}", parts.join(" AND ")))
            }
            Some(Val::None) | None => None,
            Some(value) => self.expr_sql(value, true).map(|c| format!("ON {c}")),
        };
        let joined = [lq.clone(), rq.clone()];
        let condition = match condition.map(|c| resolve(&joined, &[], &c)) {
            Some(None) => {
                self.problem(
                    at,
                    "a join condition on a column of another DataFrame is not followed",
                );
                return Val::Unknown;
            }
            Some(some) => some,
            None => None,
        };
        if condition.is_none()
            && kind != "CROSS JOIN"
            && !matches!(args.get(1, "on"), Some(Val::None) | None)
        {
            self.problem(at, "a join condition that is not read");
            return Val::Unknown;
        }
        let from = match condition {
            Some(condition) => format!("{left} {kind} {right} {condition}"),
            None => format!("{left} CROSS JOIN {right}"),
        };
        let mut next = Frame::of(from);
        next.quals = vec![lq, rq];
        next.depth = frame.depth.max(other.depth);
        next.ordered = frame.ordered && other.ordered;
        Val::Frame(Rc::new(next))
    }
}

/// The markers of a column's qualifier removed, wherever they stand.
fn strip_markers(text: &str) -> String {
    resolve(&[], &[], text).unwrap_or_default()
}

/// Resolves the markers `frame_column` leaves: a qualifier a join names stays, the frame's own
/// goes, and any other is a column of a DataFrame this one does not hold, so nothing.
fn resolve(quals: &[String], own: &[Option<&str>], text: &str) -> Option<String> {
    let strip_all = quals.is_empty() && own.is_empty();
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(open) = rest.find('\u{27e6}') {
        out.push_str(&rest[..open]);
        let after = &rest[open + '\u{27e6}'.len_utf8()..];
        match after.find('\u{27e7}') {
            Some(close) => {
                let name = &after[..close];
                if quals.iter().any(|q| q == name) {
                    out.push_str(&qualifier_sql(name));
                    out.push('.');
                } else if !strip_all && !own.contains(&Some(name)) {
                    return None;
                }
                rest = &after[close + '\u{27e7}'.len_utf8()..];
            }
            None => {
                rest = after;
            }
        }
    }
    out.push_str(rest);
    Some(out)
}

fn is_column(value: &Val<'_>) -> bool {
    matches!(value, Val::Col(_) | Val::Named(..) | Val::Case(_))
}

fn render_case(case: &Case) -> String {
    let mut out = String::from("CASE");
    for (condition, value) in &case.branches {
        out.push_str(&format!(" WHEN {condition} THEN {value}"));
    }
    if let Some(other) = &case.other {
        out.push_str(&format!(" ELSE {other}"));
    }
    out.push_str(" END");
    out
}

fn render_window(window: &Window) -> String {
    let mut parts = Vec::new();
    if !window.partition.is_empty() {
        parts.push(format!("PARTITION BY {}", window.partition.join(", ")));
    }
    if !window.order.is_empty() {
        parts.push(format!("ORDER BY {}", window.order.join(", ")));
    }
    if let Some(frame) = &window.frame {
        parts.push(frame.clone());
    }
    parts.join(" ")
}

/// The relation a path is read or written as: the path itself, quoted as a name.
fn path_relation(path: &str) -> String {
    format!("`{}`", path.replace('`', "``"))
}

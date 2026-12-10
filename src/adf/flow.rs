//! Mapping Data Flows: the script's streams followed from each source to each sink, with the
//! formula of every column composed through the transformations between them.

use std::collections::HashMap;
use std::rc::Rc;

use serde_json::Value;

use super::expr::{self, Ast, Scope};
use super::pipeline::State;
use super::refs::{self, Ctx};
use super::script::{self, Arg, Statement};
use crate::plan::val::{Refs, Val, finish_flow};
use crate::plan::{Flow, Table, Task};

/// How many columns a stream may hold, so a hostile script cannot make one grow without bound.
const MAX_COLUMNS: usize = 20_000;
/// How many columns, summed over the streams the statements of one data flow make, are built
/// before the rest of it is left unread: the cost of a read is bounded by this, whatever its
/// columns and statements.
const MAX_WORK: usize = 96 << 20;

/// What building these columns costs, in bytes: the text of each formula and what it reads, so a
/// few long formulas copied down a script weigh what they hold, not what they count.
fn weigh(cols: &[Col]) -> usize {
    cols.iter().map(|c| weight(&c.name, &c.val)).sum()
}

/// What one column costs, in bytes.
fn weight(name: &str, val: &Val) -> usize {
    name.len() + val.text.as_ref().map_or(0, String::len) + val.reads.len() * 8 + 48
}

#[derive(Clone, Debug)]
struct Col {
    name: String,
    /// The input stream the column came through a join or a lookup from, for `stream@name`.
    origin: String,
    val: Val,
}

/// The columns of a stream, with the places of their names, so a name is found without a search.
#[derive(Debug, Default)]
struct Cols {
    list: Vec<Col>,
    by_name: HashMap<String, usize>,
    by_lower: HashMap<String, usize>,
    by_origin: HashMap<(String, String), usize>,
}

impl Cols {
    fn new(list: Vec<Col>) -> Cols {
        let mut cols = Cols {
            list: Vec::new(),
            ..Cols::default()
        };
        for (at, c) in list.iter().enumerate() {
            cols.by_name.entry(c.name.clone()).or_insert(at);
            cols.by_lower.entry(c.name.to_lowercase()).or_insert(at);
            cols.by_origin
                .entry((c.origin.clone(), c.name.clone()))
                .or_insert(at);
        }
        cols.list = list;
        cols
    }

    /// The column of this name, exactly or in any case.
    fn find(&self, name: &str) -> Option<&Col> {
        self.by_name
            .get(name)
            .or_else(|| self.by_lower.get(&name.to_lowercase()))
            .map(|&at| &self.list[at])
    }

    /// The column of this name that came from the stream `origin`.
    fn find_from(&self, origin: &str, name: &str) -> Option<&Col> {
        self.by_origin
            .get(&(origin.to_string(), name.to_string()))
            .map(|&at| &self.list[at])
    }

    fn len(&self) -> usize {
        self.list.len()
    }
}

/// A stream: shared between the statements that read it, and copied only by one that changes its
/// columns.
#[derive(Clone, Debug, Default)]
struct Stream {
    cols: Rc<Cols>,
    /// Tables a column the stream does not list is read from, as schema drift lets it be.
    drift: Vec<usize>,
    /// Columns read to decide which rows go on: filters, join keys, grouping.
    decides: Vec<usize>,
}

impl Stream {
    fn with(cols: Vec<Col>, drift: Vec<usize>, decides: Vec<usize>) -> Stream {
        Stream {
            cols: Rc::new(Cols::new(cols)),
            drift,
            decides,
        }
    }
}

struct Flows<'a> {
    state: &'a State<'a>,
    flow_name: &'a str,
    refs: Refs,
    tables: Vec<Table>,
    streams: HashMap<String, Stream>,
    parameters: HashMap<String, Val>,
    warnings: Vec<String>,
    /// What has been warned of, so a pattern in every statement is one warning.
    said: Vec<String>,
    out: Vec<Flow>,
    datasets: &'a Value,
    /// The tables the data flow's sources and sinks are, by `sources:name` and `sinks:name`.
    resolved: &'a HashMap<String, Result<Table, String>>,
    /// Columns built so far, against `MAX_WORK`.
    work: usize,
    stopped: bool,
}

/// The tables the sources and the sinks of a data flow are for this activity: what the datasets
/// they name, with the parameters the activity passes, come to under the values it sees.
fn resolve_tables(
    state: &State<'_>,
    props: &Value,
    ctx: &Ctx,
    dataset_parameters: &Value,
) -> HashMap<String, Result<Table, String>> {
    let tp = props.get("typeProperties").unwrap_or(&Value::Null);
    let mut out = HashMap::new();
    for list in ["sources", "sinks"] {
        let Some(Value::Array(entries)) = tp.get(list) else {
            continue;
        };
        for entry in entries {
            let (Some(stream), Some(reference)) = (
                entry.get("name").and_then(Value::as_str),
                entry.get("dataset"),
            ) else {
                continue;
            };
            let mut passed = reference.clone();
            // Parameters the activity passes for this stream, then those the data flow sets itself.
            if let Some(Value::Object(given)) = dataset_parameters.get(stream)
                && let Value::Object(o) = &mut passed
            {
                let mut merged = o
                    .get("parameters")
                    .and_then(Value::as_object)
                    .cloned()
                    .unwrap_or_default();
                for (k, v) in given {
                    merged.insert(k.clone(), v.clone());
                }
                o.insert("parameters".to_string(), Value::Object(merged));
            }
            out.insert(
                format!("{list}:{stream}"),
                refs::dataset_table(state.factory, &passed, ctx),
            );
        }
    }
    out
}

/// An Execute Data Flow activity: the flows its data flow writes.
pub fn activity(state: &mut State<'_>, a: &Value, task: &mut Task, ctx: &Ctx) {
    let tp = a.get("typeProperties").unwrap_or(&Value::Null);
    let reference = tp.get("dataflow").unwrap_or(&Value::Null);
    let Some(name) = reference.get("referenceName").and_then(Value::as_str) else {
        task.warnings
            .push("the data flow it runs is not named".to_string());
        return;
    };
    let Some(resource) = state.factory.dataflows.get(name) else {
        task.warnings
            .push(format!("data flow {name} is not in the repository"));
        return;
    };
    let datasets = reference.get("datasetParameters").unwrap_or(&Value::Null);
    let overrides = reference.get("parameters").unwrap_or(&Value::Null);
    let resolved = resolve_tables(state, &resource.props, ctx, datasets);
    // A data flow is read once for what it is run with: the tables its streams come to and the
    // values it is given, which is all of the activity's context it can see.
    let mut tables: Vec<(&String, &Result<Table, String>)> = resolved.iter().collect();
    tables.sort_by(|x, y| x.0.cmp(y.0));
    let key = format!("{name}\u{0}{overrides}\u{0}{tables:?}");
    let (flows, warnings) = match state.memo.get(&key) {
        Some(found) => found.clone(),
        None => {
            let made = read(state, resource, name, &resolved, overrides);
            state.memo.insert(key, made.clone());
            made
        }
    };
    for flow in flows {
        if !task.flows.contains(&flow) {
            task.flows.push(flow);
        }
    }
    for w in warnings {
        if !task.warnings.contains(&w) {
            task.warnings.push(w);
        }
    }
}

fn read(
    state: &State<'_>,
    resource: &super::Resource,
    name: &str,
    resolved: &HashMap<String, Result<Table, String>>,
    overrides: &Value,
) -> (Vec<Flow>, Vec<String>) {
    let tp = resource.props.get("typeProperties").unwrap_or(&Value::Null);
    let script_text = match tp.get("scriptLines") {
        Some(Value::Array(lines)) => lines
            .iter()
            .filter_map(Value::as_str)
            .collect::<Vec<_>>()
            .join("\n"),
        _ => tp
            .get("script")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
    };
    if script_text.trim().is_empty() {
        return (Vec::new(), vec![format!("data flow {name} has no script")]);
    }
    let script = match script::parse(&script_text) {
        Ok(s) => s,
        Err(why) => {
            return (
                Vec::new(),
                vec![format!("data flow {name}: script is not read: {why}")],
            );
        }
    };
    let none = Value::Null;
    let mut flows = Flows {
        state,
        flow_name: name,
        refs: Refs::default(),
        tables: Vec::new(),
        streams: HashMap::new(),
        parameters: HashMap::new(),
        warnings: Vec::new(),
        said: Vec::new(),
        out: Vec::new(),
        datasets: tp.get("sources").unwrap_or(&none),
        resolved,
        work: 0,
        stopped: false,
    };
    flows.parameters(&script, overrides);
    let sinks = tp.get("sinks").unwrap_or(&none);
    for statement in &script.statements {
        if flows.stopped {
            break;
        }
        flows.statement(statement, sinks);
    }
    (
        flows.out,
        flows
            .warnings
            .into_iter()
            .map(|w| format!("data flow {name}: {w}"))
            .collect(),
    )
}

fn string_flag(declared: &str) -> bool {
    declared.trim().to_ascii_lowercase().starts_with("string")
}

fn sql_type(declared: &str) -> Option<&'static str> {
    let d = declared.trim().to_ascii_lowercase();
    let base = d.split(['(', '[']).next().unwrap_or("").trim();
    Some(match base {
        "string" => "VARCHAR",
        "integer" => "INT",
        "long" => "BIGINT",
        "short" => "SMALLINT",
        "byte" => "TINYINT",
        "float" => "FLOAT",
        "double" => "DOUBLE",
        "decimal" => "DECIMAL",
        "boolean" => "BOOLEAN",
        "date" => "DATE",
        "timestamp" => "TIMESTAMP",
        _ => return None,
    })
}

struct Inputs<'s> {
    names: Vec<&'s str>,
    streams: Vec<&'s Stream>,
}

/// Columns a statement has made so far and the later items of it read, by name.
type Overlay = HashMap<String, Val>;

struct Lookup<'a, 's> {
    flows: &'a mut Flows<'s>,
    inputs: Inputs<'a>,
    overlay: &'a Overlay,
}

impl Scope for Lookup<'_, '_> {
    fn column(&mut self, stream: Option<&str>, name: &str) -> Val {
        // A column an earlier item of the same statement made is the one a later item reads.
        if stream.is_none()
            && let Some(found) = self.overlay.get(name)
        {
            return found.clone();
        }
        for (i, input) in self.inputs.streams.iter().enumerate() {
            if let Some(wanted) = stream
                && self.inputs.names[i] != wanted
            {
                // A column that came into the stream through a join keeps the name of its side.
                if let Some(found) = input.cols.find_from(wanted, name) {
                    return found.val.clone();
                }
                continue;
            }
            if let Some(found) = input.cols.find(name) {
                return found.val.clone();
            }
        }
        for (i, input) in self.inputs.streams.iter().enumerate() {
            if stream.is_some_and(|w| self.inputs.names[i] != w) {
                continue;
            }
            if let Some(&table) = input.drift.first() {
                let id = self.flows.refs.intern(table, name);
                return Val::read(id, false);
            }
        }
        let said = format!("column {name} is not in the stream");
        self.flows.say(said);
        Val::unknown(Vec::new())
    }

    fn parameter(&mut self, name: &str) -> Val {
        self.flows
            .parameters
            .get(name)
            .cloned()
            .unwrap_or_else(|| Val::call("PARAM", &[Val::string(name)]))
    }
}

impl<'s> Flows<'s> {
    fn say(&mut self, warning: String) {
        if !self.said.contains(&warning) {
            self.said.push(warning.clone());
            self.warnings.push(warning);
        }
    }

    /// Counts `n` columns built against the work one data flow may cost; false once it is spent.
    fn charge(&mut self, n: usize) -> bool {
        self.work += n;
        if self.work > MAX_WORK {
            if !self.stopped {
                self.say(format!(
                    "too much work: its columns and statements come to more than {MAX_WORK} bytes of columns built, so the rest is not followed"
                ));
            }
            self.stopped = true;
        }
        !self.stopped
    }

    fn parameters(&mut self, script: &script::Script, overrides: &Value) {
        let empty = Overlay::new();
        for (name, default) in &script.parameters {
            let given = overrides.get(name).map(|v| match v {
                Value::Object(o) => o
                    .get("value")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
                Value::String(s) => s.clone(),
                other => other.to_string(),
            });
            let source = given.or_else(|| default.clone());
            let Some(source) = source else { continue };
            // A parameter's value is an expression of the data flow language over no columns.
            if let Ok(ast) = expr::parse(&source)
                && matches!(ast, Ast::Number(_) | Ast::Text(_) | Ast::Call(_, _))
            {
                let mut scope = Lookup {
                    flows: self,
                    inputs: Inputs {
                        names: Vec::new(),
                        streams: Vec::new(),
                    },
                    overlay: &empty,
                };
                let val = expr::translate(&ast, &mut scope);
                if val.text.is_some() && val.reads.is_empty() {
                    self.parameters.insert(name.clone(), val);
                }
            }
        }
    }

    /// An expression's value over the columns of `inputs`; one that is not read keeps the
    /// columns it names, with the reason as a warning.
    fn eval(&mut self, text: &str, names: &[&str], streams: &[&Stream], context: &str) -> Val {
        self.eval_over(text, names, streams, context, &Overlay::new())
    }

    fn eval_over(
        &mut self,
        text: &str,
        names: &[&str],
        streams: &[&Stream],
        context: &str,
        overlay: &Overlay,
    ) -> Val {
        match expr::parse(text) {
            Ok(ast) => {
                let mut scope = Lookup {
                    flows: self,
                    inputs: Inputs {
                        names: names.to_vec(),
                        streams: streams.to_vec(),
                    },
                    overlay,
                };
                expr::translate(&ast, &mut scope)
            }
            Err(why) => {
                self.say(format!(
                    "{context}: the expression `{}` is not read: {why}",
                    brief(text)
                ));
                let mut reads: Vec<usize> = Vec::new();
                let mut seen: Vec<&str> = Vec::new();
                for word in text.split(|c: char| !(c.is_alphanumeric() || c == '_')) {
                    if word.is_empty()
                        || word.chars().next().is_some_and(|c| c.is_ascii_digit())
                        || seen.contains(&word)
                    {
                        continue;
                    }
                    seen.push(word);
                    if let Some(v) = overlay.get(word) {
                        reads.extend(v.reads.iter().copied());
                        continue;
                    }
                    for s in streams {
                        if let Some(c) = s.cols.find(word) {
                            reads.extend(c.val.reads.iter().copied());
                            break;
                        }
                    }
                }
                reads.dedup();
                Val::unknown(reads)
            }
        }
    }

    fn statement(&mut self, st: &Statement, sinks: &Value) {
        let items = script::split_top(&st.args, b',');
        let context = format!(
            "{} {}",
            st.kind,
            st.outputs.first().map_or("", String::as_str)
        );
        let inputs: Vec<(String, Stream)> = st
            .inputs
            .iter()
            .map(|n| (n.clone(), self.streams.get(n).cloned().unwrap_or_default()))
            .collect();
        if st.kind != "source" && st.inputs.iter().any(|n| !self.streams.contains_key(n)) {
            let missing: Vec<&str> = st
                .inputs
                .iter()
                .filter(|n| !self.streams.contains_key(*n))
                .map(String::as_str)
                .collect();
            self.say(format!(
                "{context}: reads {} which no statement before it makes",
                missing.join(", ")
            ));
        }
        let first = inputs.first().map(|(_, s)| s.clone()).unwrap_or_default();
        let names: Vec<&str> = inputs.iter().map(|(n, _)| n.as_str()).collect();
        let streams: Vec<&Stream> = inputs.iter().map(|(_, s)| s).collect();
        let mut result = first.clone();
        match st.kind.as_str() {
            "source" => {
                let name = st.outputs[0].clone();
                result = self.source(&name, &items);
            }
            "sink" => {
                let name = st.outputs[0].clone();
                self.sink(&name, &items, &first, sinks);
                return;
            }
            "derive" | "window" | "rank" | "surrogateKey" | "cast" | "keyGenerate" => {
                result = self.derive(&st.kind, &items, &names, &streams, &context);
            }
            "select" => {
                result = self.select(&items, &names, &streams, &context);
            }
            "filter" | "assert" | "alterRow" | "exists" | "sort" | "split" | "conditionalSplit" => {
                for item in &items {
                    let expression = match script::classify(item) {
                        Arg::Named(..) => continue,
                        Arg::Assign(_, e) => e.to_string(),
                        Arg::Bare(e) => match script::call_of(e) {
                            Some((
                                "asc" | "desc" | "insertIf" | "updateIf" | "deleteIf" | "upsertIf"
                                | "expect" | "expectTrue" | "expectUnique" | "expectIsNull",
                                inner,
                            )) => script::split_top(inner, b',')
                                .first()
                                .map(|s| (*s).to_string())
                                .unwrap_or_default(),
                            _ => e.to_string(),
                        },
                    };
                    if expression.is_empty()
                        || expression.chars().all(|c| c.is_alphabetic() || c == '_')
                            && st.kind == "sort"
                    {
                        continue;
                    }
                    let val = self.eval(&expression, &names, &streams, &context);
                    result.decides.extend(val.reads.iter().copied());
                }
            }
            "join" | "lookup" => {
                let mut cols = Vec::new();
                let mut decides = Vec::new();
                let mut drift = Vec::new();
                for (name, stream) in &inputs {
                    cols.extend(stream.cols.list.iter().map(|c| Col {
                        origin: name.clone(),
                        ..c.clone()
                    }));
                    decides.extend(stream.decides.iter().copied());
                    drift.extend(stream.drift.iter().copied());
                }
                if !self.charge(weigh(&cols)) {
                    return;
                }
                result = Stream::with(cols, drift, decides);
                for item in &items {
                    if let Arg::Bare(e) = script::classify(item) {
                        let val = self.eval(e, &names, &streams, &context);
                        result.decides.extend(val.reads.iter().copied());
                    }
                }
            }
            "union" => {
                let by_name = items.iter().any(|i| matches!(script::classify(i), Arg::Named("byName", v) if v.trim() == "true"));
                result = self.union(&inputs, by_name);
            }
            "aggregate" => {
                result = self.aggregate(&items, &names, &streams, &first, &context);
            }
            other => {
                // The columns may be new, renamed or reshaped, so none is the column it was.
                let list: Vec<Col> = first
                    .cols
                    .list
                    .iter()
                    .map(|c| Col {
                        val: Val::unknown(c.val.reads.clone()),
                        ..c.clone()
                    })
                    .collect();
                result.cols = Rc::new(Cols::new(list));
                self.say(format!(
                    "{context}: `{other}` is not followed, its columns keep what they read and have no formula"
                ));
            }
        }
        if result.cols.len() > MAX_COLUMNS {
            let mut kept = result.cols.list.clone();
            kept.truncate(MAX_COLUMNS);
            result.cols = Rc::new(Cols::new(kept));
            self.say(format!(
                "{context}: more than {MAX_COLUMNS} columns, the rest are not followed"
            ));
        }
        result.decides.sort_unstable();
        result.decides.dedup();
        for output in &st.outputs {
            self.streams.insert(output.clone(), result.clone());
        }
    }

    fn source(&mut self, name: &str, items: &[&str]) -> Stream {
        let mut declared: Vec<(String, bool)> = Vec::new();
        let mut drift = false;
        let mut query: Option<String> = None;
        for item in items {
            match script::classify(item) {
                Arg::Named("allowSchemaDrift", v) => drift = v.trim() == "true",
                Arg::Named("query", v) => query = script::unquote(v),
                Arg::Bare(e) => {
                    if let Some(("output", inner)) = script::call_of(e) {
                        for column in script::split_top(inner, b',') {
                            let (n, ty) = column.split_once(" as ").unwrap_or((column, ""));
                            declared.push((script::bare_name(n), string_flag(ty)));
                        }
                    }
                }
                _ => {}
            }
        }
        let table = self.table_in(self.datasets, "sources", name, query);
        let mut cols: Vec<Col> = Vec::new();
        let mut stream_drift = Vec::new();
        match table {
            Some(index) => {
                for (column, string) in &declared {
                    let id = self.refs.intern(index, column);
                    cols.push(Col {
                        name: column.clone(),
                        origin: name.to_string(),
                        val: Val::read(id, *string),
                    });
                }
                if drift || declared.is_empty() {
                    stream_drift.push(index);
                }
            }
            None => {
                for (column, _) in &declared {
                    cols.push(Col {
                        name: column.clone(),
                        origin: name.to_string(),
                        val: Val::unknown(Vec::new()),
                    });
                }
            }
        }
        self.charge(weigh(&cols));
        Stream::with(cols, stream_drift, Vec::new())
    }

    /// The index in `tables` of the table a source or sink stream reads or writes.
    fn table_in(
        &mut self,
        endpoints: &Value,
        list: &str,
        stream: &str,
        query: Option<String>,
    ) -> Option<usize> {
        let entry = endpoints.as_array().and_then(|l| {
            l.iter()
                .find(|e| e.get("name").and_then(Value::as_str) == Some(stream))
        });
        let Some(entry) = entry else {
            self.say(format!("{stream}: no dataset is listed for it"));
            return None;
        };
        if entry.get("dataset").is_none() {
            self.say(format!(
                "{stream}: it uses an inline dataset, which is not read"
            ));
            return None;
        }
        let found = match self.resolved.get(&format!("{list}:{stream}")) {
            Some(found) => found.clone(),
            None => Err("its dataset is not read".to_string()),
        };
        let query = query.filter(|sql| !sql.trim().is_empty());
        let table = match (found, query) {
            (Ok(table), Some(sql)) => {
                let id = format!("{}.{}.{stream}", self.state.pipeline, self.flow_name);
                let on = table.parts.first().cloned().unwrap_or_default();
                Table::query(id, sql, table.dialect.or(Some("tsql"))).on(&on)
            }
            (Ok(table), None) => table,
            (Err(_), Some(sql)) => {
                let id = format!("{}.{}.{stream}", self.state.pipeline, self.flow_name);
                Table::query(id, sql, Some("tsql"))
            }
            (Err(why), None) => {
                self.say(format!("{stream}: {why}"));
                return None;
            }
        };
        if let Some(at) = self.tables.iter().position(|t| *t == table) {
            return Some(at);
        }
        self.tables.push(table);
        Some(self.tables.len() - 1)
    }

    fn derive(
        &mut self,
        kind: &str,
        items: &[&str],
        names: &[&str],
        streams: &[&Stream],
        context: &str,
    ) -> Stream {
        let first = streams.first().map(|s| (*s).clone()).unwrap_or_default();
        let mut decides = first.decides.clone();
        let origin = names.first().copied().unwrap_or("").to_string();
        let window = kind == "window";
        // What a window is over: its partition and its order. They shape each column it makes,
        // and do not decide which rows go on.
        let mut over: Vec<usize> = Vec::new();
        if window {
            for item in items {
                if let Some((f, inner)) = script::call_of(item)
                    && matches!(f, "over" | "asc" | "desc")
                {
                    for column in script::split_top(inner, b',')
                        .into_iter()
                        .take(if f == "over" { usize::MAX } else { 1 })
                    {
                        over.extend(self.eval(column, names, streams, context).reads);
                    }
                }
            }
        }
        // The columns the statement makes, in the order it lists them; each can read the ones
        // before it.
        let mut added: Vec<(String, Val)> = Vec::new();
        let mut charged = 0;
        let mut overlay = Overlay::new();
        for item in items {
            match script::classify(item) {
                Arg::Assign(name, expression) if name != "$$" && !name.starts_with("each") => {
                    let name = script::bare_name(name.split(" as ").next().unwrap_or(name));
                    let mut val = self.eval_over(expression, names, streams, context, &overlay);
                    if window {
                        // A window function is a function of its window, not of the whole
                        // stream: its formula is not a plain aggregate, so it keeps its reads.
                        let mut reads = val.reads.clone();
                        reads.extend(over.iter().copied());
                        val = Val::unknown(reads);
                    }
                    overlay.insert(name.clone(), val.clone());
                    added.push((name, val));
                }
                Arg::Assign(..) => self.say(format!("{context}: a pattern rule is not followed")),
                Arg::Bare(e) => match script::call_of(e) {
                    Some(("each", _)) => {
                        self.say(format!("{context}: a pattern rule is not followed"))
                    }
                    Some(("output", inner)) if kind == "cast" => {
                        for column in script::split_top(inner, b',') {
                            let (n, ty) = column.split_once(" as ").unwrap_or((column, ""));
                            let name = script::bare_name(n);
                            let val = self.eval_over(
                                &format!("{{{name}}}"),
                                names,
                                streams,
                                context,
                                &overlay,
                            );
                            let casted = match sql_type(ty) {
                                Some(sql) => {
                                    let text = val.wrapped().map(|t| format!("CAST({t} AS {sql})"));
                                    Val::combine(text, &[val], true).with_string(string_flag(ty))
                                }
                                None => Val::combine(None, &[val], true),
                            };
                            overlay.insert(name.clone(), casted.clone());
                            added.push((name, casted));
                        }
                    }
                    Some(("output", inner))
                        if matches!(kind, "rank" | "surrogateKey" | "keyGenerate") =>
                    {
                        let mut reads = Vec::new();
                        for other in items {
                            if let Some((f, args)) = script::call_of(other)
                                && matches!(f, "asc" | "desc")
                            {
                                for column in script::split_top(args, b',').into_iter().take(1) {
                                    reads.extend(self.eval(column, names, streams, context).reads);
                                }
                            }
                        }
                        for column in script::split_top(inner, b',') {
                            let n = column.split_once(" as ").map_or(column, |(n, _)| n);
                            let name = script::bare_name(n);
                            let val = Val::unknown(reads.clone());
                            overlay.insert(name.clone(), val.clone());
                            added.push((name, val));
                        }
                    }
                    _ => {}
                },
                Arg::Named(..) => {}
            }
            // A column is charged as it is built, with the copy the overlay keeps, so a statement
            // of many columns that each name a long formula stops before it holds them all.
            for (name, val) in &added[charged..] {
                self.charge(2 * weight(name, val));
            }
            charged = added.len();
            if self.stopped {
                break;
            }
        }
        decides.sort_unstable();
        decides.dedup();
        if added.is_empty() {
            return Stream { decides, ..first };
        }
        let mut list = first.cols.list.clone();
        let mut at: HashMap<String, usize> = first
            .cols
            .list
            .iter()
            .enumerate()
            .map(|(i, c)| (c.name.clone(), i))
            .collect();
        for (name, val) in added {
            let col = Col {
                name: name.clone(),
                origin: origin.clone(),
                val,
            };
            match at.get(&name) {
                Some(&place) => list[place] = col,
                None => {
                    at.insert(name, list.len());
                    list.push(col);
                }
            }
        }
        self.charge(weigh(&list));
        Stream::with(list, first.drift.clone(), decides)
    }

    /// The pairs (new name, expression) a `mapColumn(...)` lists, and whether it has a pattern.
    fn mapping(&mut self, items: &[&str], context: &str) -> (Vec<(String, String)>, bool) {
        let mut pairs = Vec::new();
        let mut pattern = false;
        for item in items {
            let Some(("mapColumn", inner)) = script::call_of(item) else {
                continue;
            };
            for entry in script::split_top(inner, b',') {
                match script::classify(entry) {
                    Arg::Assign(new, old) => pairs.push((script::bare_name(new), old.to_string())),
                    Arg::Bare(e) if script::call_of(e).is_some_and(|(f, _)| f == "each") => {
                        pattern = true
                    }
                    Arg::Bare(e) => pairs.push((script::bare_name(e), e.to_string())),
                    Arg::Named(..) => {}
                }
            }
        }
        if pattern {
            self.say(format!(
                "{context}: a pattern rule is not followed, the other columns pass on"
            ));
        }
        (pairs, pattern)
    }

    fn select(
        &mut self,
        items: &[&str],
        names: &[&str],
        streams: &[&Stream],
        context: &str,
    ) -> Stream {
        let input = streams.first().map(|s| (*s).clone()).unwrap_or_default();
        let (pairs, pattern) = self.mapping(items, context);
        let has_mapping = items
            .iter()
            .any(|i| script::call_of(i).is_some_and(|(f, _)| f == "mapColumn"));
        if !has_mapping {
            return input;
        }
        let mut cols: Vec<Col> = Vec::new();
        let origin = names.first().copied().unwrap_or("").to_string();
        for (new, old) in pairs {
            let val = self.eval(&old, names, streams, context);
            cols.push(Col {
                name: new,
                origin: origin.clone(),
                val,
            });
        }
        if pattern {
            for col in &input.cols.list {
                if !cols.iter().any(|c| c.name == col.name) {
                    cols.push(col.clone());
                }
            }
        }
        self.charge(weigh(&cols));
        Stream::with(cols, input.drift.clone(), input.decides.clone())
    }

    fn union(&mut self, inputs: &[(String, Stream)], by_name: bool) -> Stream {
        let Some((first_name, first)) = inputs.first() else {
            return Stream::default();
        };
        let mut decides = Vec::new();
        for (_, s) in inputs {
            decides.extend(s.decides.iter().copied());
        }
        // By name, the columns are those of every input, the first's first; by position, those of
        // the first, which the others' follow.
        let mut shape: Vec<(String, Option<usize>)> = first
            .cols
            .list
            .iter()
            .enumerate()
            .map(|(at, c)| (c.name.clone(), Some(at)))
            .collect();
        if by_name {
            for (_, other) in &inputs[1..] {
                for c in &other.cols.list {
                    if !shape.iter().any(|(n, _)| n.eq_ignore_ascii_case(&c.name)) {
                        shape.push((c.name.clone(), None));
                    }
                }
            }
        }
        let mut cols: Vec<Col> = Vec::new();
        for (position, (name, in_first)) in shape.iter().enumerate() {
            let mut vals: Vec<Val> = Vec::new();
            if let Some(at) = in_first {
                vals.push(first.cols.list[*at].val.clone());
            }
            for (_, other) in &inputs[1..] {
                let found = if by_name {
                    other.cols.find(name)
                } else {
                    other.cols.list.get(position)
                };
                if let Some(c) = found {
                    vals.push(c.val.clone());
                }
            }
            let same = vals.iter().all(|v| v.text == vals[0].text);
            let merged = if same && vals.len() == inputs.len() {
                let mut v = Val::combine(vals[0].text.clone(), &vals, vals[0].atom);
                v.string = vals[0].string;
                v
            } else {
                Val::combine(None, &vals, true)
            };
            cols.push(Col {
                name: name.clone(),
                origin: first_name.clone(),
                val: merged,
            });
        }
        self.charge(weigh(&cols));
        Stream::with(cols, first.drift.clone(), decides)
    }

    fn aggregate(
        &mut self,
        items: &[&str],
        names: &[&str],
        streams: &[&Stream],
        first: &Stream,
        context: &str,
    ) -> Stream {
        let mut cols: Vec<Col> = Vec::new();
        let mut decides = first.decides.clone();
        let origin = names.first().copied().unwrap_or("").to_string();
        for item in items {
            if let Some(("groupBy", inner)) = script::call_of(item) {
                for entry in script::split_top(inner, b',') {
                    let (name, expression) = match script::classify(entry) {
                        Arg::Assign(n, e) => (script::bare_name(n), e.to_string()),
                        _ => (script::bare_name(entry), entry.to_string()),
                    };
                    let val = self.eval(&expression, names, streams, context);
                    decides.extend(val.reads.iter().copied());
                    cols.push(Col {
                        name,
                        origin: origin.clone(),
                        val,
                    });
                }
            }
        }
        for item in items {
            match script::classify(item) {
                Arg::Assign(name, expression) => {
                    let name = script::bare_name(name);
                    let mut val = self.eval(expression, names, streams, context);
                    val.aggregate = true;
                    cols.push(Col {
                        name,
                        origin: origin.clone(),
                        val,
                    });
                }
                Arg::Bare(e) if script::call_of(e).is_some_and(|(f, _)| f == "each") => {
                    self.say(format!("{context}: a pattern rule is not followed"));
                }
                _ => {}
            }
        }
        self.charge(weigh(&cols));
        Stream::with(cols, Vec::new(), decides)
    }

    fn sink(&mut self, name: &str, items: &[&str], input: &Stream, sinks: &Value) {
        let context = format!("sink {name}");
        let Some(index) = self.table_in(sinks, "sinks", name, None) else {
            return;
        };
        let (pairs, pattern) = self.mapping(items, &context);
        let has_mapping = items
            .iter()
            .any(|i| script::call_of(i).is_some_and(|(f, _)| f == "mapColumn"));
        let mut declared: Vec<String> = Vec::new();
        for item in items {
            if let Arg::Bare(e) = script::classify(item)
                && let Some(("input", inner)) = script::call_of(e)
            {
                for column in script::split_top(inner, b',') {
                    declared.push(script::bare_name(
                        column.split_once(" as ").map_or(column, |(n, _)| n),
                    ));
                }
            }
        }
        let mut cols: Vec<(String, Val)> = Vec::new();
        if has_mapping {
            for (new, old) in pairs {
                let val = self.eval(&old, &[name], &[input], &context);
                cols.push((new, val));
            }
        }
        if !has_mapping || pattern {
            let mut taken: std::collections::HashSet<String> =
                cols.iter().map(|(n, _)| n.clone()).collect();
            for c in &input.cols.list {
                if taken.insert(c.name.clone()) {
                    cols.push((c.name.clone(), c.val.clone()));
                }
            }
            for column in declared {
                if !taken.contains(&column)
                    && let Some(&table) = input.drift.first()
                {
                    let id = self.refs.intern(table, &column);
                    taken.insert(column.clone());
                    cols.push((column, Val::read(id, false)));
                }
            }
        }
        let target = self.tables[index].clone();
        let weight: usize = cols
            .iter()
            .map(|(n, v)| n.len() + v.text.as_ref().map_or(0, String::len) + v.reads.len() * 8 + 48)
            .sum();
        if !self.charge(weight) {
            return;
        }
        let mut flow = finish_flow(target, &cols, &input.decides, &self.refs, &self.tables);
        for w in std::mem::take(&mut flow.warnings) {
            self.say(format!("{context}: {w}"));
        }
        self.out.push(flow);
    }
}

fn brief(text: &str) -> String {
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() > 60 {
        format!("{}...", flat.chars().take(60).collect::<String>())
    } else {
        flat
    }
}

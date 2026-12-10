//! A pipeline's activities as tasks: what each reads and writes, the SQL it runs, and the order
//! `dependsOn` gives them.

use std::collections::HashMap;
use std::rc::Rc;

use serde_json::Value;

use super::refs::{self, Ctx, dialect, query_dialect};
use super::{Factory, Resource, flow};
use crate::plan::val::{Refs, Val};
use crate::plan::{Dependency, Flow, Pipeline, SqlText, Table, Task};

/// How deep ForEach, If and Until may nest.
const MAX_DEPTH: usize = 16;
/// The most items of a literal list a ForEach is expanded for.
const MAX_ITEMS: usize = 256;
/// The most activities one pipeline is read for.
const MAX_ACTIVITIES: usize = 20_000;
/// The most times an activity is read, counting each item of each ForEach it is inside, so the
/// reading of a pipeline costs a bounded amount whatever it nests.
const MAX_READS: usize = 100_000;

/// The flows a data flow gave and the warnings it made, by what it was run with.
pub type Memo = HashMap<String, (Vec<Flow>, Vec<String>)>;

pub struct State<'a> {
    pub factory: &'a Factory,
    pub pipeline: &'a str,
    pub tasks: Vec<Task>,
    pub warnings: Vec<String>,
    /// Data flows already read, for the activities that run one with the same tables and values.
    pub memo: Memo,
    reads: usize,
    synapse: bool,
}

/// The variables an activity of the list or the lists inside it sets, with the activity.
fn assigned_variables(list: Option<&Value>, depth: usize, out: &mut Vec<(String, String)>) {
    let Some(Value::Array(items)) = list else {
        return;
    };
    if depth > MAX_DEPTH {
        return;
    }
    for a in items {
        let tp = a.get("typeProperties").unwrap_or(&Value::Null);
        if matches!(str_of(a, "type"), Some("SetVariable" | "AppendVariable"))
            && let Some(variable) = str_of(tp, "variableName")
        {
            out.push((
                variable.to_string(),
                str_of(a, "name").unwrap_or("").to_string(),
            ));
        }
        for key in [
            "activities",
            "ifTrueActivities",
            "ifFalseActivities",
            "defaultActivities",
        ] {
            assigned_variables(tp.get(key), depth + 1, out);
        }
        if let Some(Value::Array(cases)) = tp.get("cases") {
            for case in cases {
                assigned_variables(case.get("activities"), depth + 1, out);
            }
        }
    }
}

pub fn read(factory: &Factory, resource: &Resource) -> Pipeline {
    let props = &resource.props;
    let mut base = Ctx {
        parameters: Rc::new(Ctx::defaults(props.get("parameters"))),
        variables: Rc::new(Ctx::defaults(props.get("variables"))),
        ..Ctx::default()
    };
    let mut state = State {
        factory,
        pipeline: &resource.name,
        tasks: Vec::new(),
        warnings: Vec::new(),
        memo: HashMap::new(),
        reads: 0,
        synapse: false,
    };
    // A default is the value a run has only when nothing else gives one: a caller or a trigger
    // that passes a parameter, or an activity that sets a variable, makes the default not the
    // value, and a value that is not known is not guessed.
    if let Some(passed) = factory.passed.get(&resource.name) {
        let mut names: Vec<&String> = passed.keys().collect();
        names.sort();
        for name in names {
            if Rc::make_mut(&mut base.parameters).remove(name).is_some() {
                state.warnings.push(format!(
                    "parameter {name} is passed by {}, so its default value is not what the pipeline runs with",
                    passed[name].join(", ")
                ));
            }
        }
    }
    let mut assigned = Vec::new();
    assigned_variables(props.get("activities"), 0, &mut assigned);
    for (variable, activity) in assigned {
        if Rc::make_mut(&mut base.variables)
            .remove(&variable)
            .is_some()
        {
            state.warnings.push(format!(
                "variable {variable} is set by {activity}, so its default value is not what the pipeline runs with"
            ));
        }
    }
    state.list(props.get("activities"), None, &[base], 0);
    let system = if resource.system == "adf" && state.synapse {
        "synapse"
    } else {
        resource.system
    };
    Pipeline {
        system,
        name: resource.name.clone(),
        path: resource.path.clone(),
        description: props
            .get("description")
            .and_then(Value::as_str)
            .map(str::to_string),
        folder: props
            .get("folder")
            .and_then(|f| f.get("name"))
            .and_then(Value::as_str)
            .map(str::to_string),
        tasks: state.tasks,
        warnings: state.warnings,
    }
}

fn str_of<'v>(value: &'v Value, key: &str) -> Option<&'v str> {
    value.get(key).and_then(Value::as_str)
}

impl State<'_> {
    fn list(&mut self, list: Option<&Value>, parent: Option<&str>, ctxs: &[Ctx], depth: usize) {
        let Some(Value::Array(items)) = list else {
            return;
        };
        if depth > MAX_DEPTH {
            self.warnings.push(format!(
                "activities nest more than {MAX_DEPTH} deep, the rest are not read"
            ));
            return;
        }
        for activity in items {
            if self.tasks.len() >= MAX_ACTIVITIES {
                self.warnings.push(format!(
                    "more than {MAX_ACTIVITIES} activities, the rest are not read"
                ));
                return;
            }
            self.activity(activity, parent, ctxs, depth);
        }
    }

    fn activity(&mut self, a: &Value, parent: Option<&str>, ctxs: &[Ctx], depth: usize) {
        let (Some(name), operator) = (str_of(a, "name"), str_of(a, "type").unwrap_or("Activity"))
        else {
            self.warnings.push("an activity has no name".to_string());
            return;
        };
        let tp = a.get("typeProperties").unwrap_or(&Value::Null);
        let ctxs = if self.reads >= MAX_READS {
            let said = format!(
                "too much to read: from {name} on, an activity is read for one case, not for each item of a ForEach"
            );
            if !self
                .warnings
                .iter()
                .any(|w| w.starts_with("too much to read"))
            {
                self.warnings.push(said);
            }
            &ctxs[..ctxs.len().min(1)]
        } else {
            ctxs
        };
        self.reads += ctxs.len();
        let mut task = Task {
            name: name.to_string(),
            operator: operator.to_string(),
            description: str_of(a, "description").map(str::to_string),
            parent: parent.map(str::to_string),
            depends_on: dependencies(a),
            ..Task::default()
        };
        let mut child_ctxs: Vec<Ctx> = ctxs.to_vec();
        match operator {
            "Copy" => {
                for ctx in ctxs {
                    self.copy(a, &mut task, ctx);
                }
            }
            "ExecuteDataFlow" => {
                for ctx in ctxs {
                    flow::activity(self, a, &mut task, ctx);
                }
            }
            "Script" => {
                let dialect = a
                    .get("linkedServiceName")
                    .and_then(|l| str_of(l, "referenceName"))
                    .and_then(|n| self.factory.linked.get(n))
                    .and_then(|l| str_of(&l.props, "type"))
                    .and_then(dialect)
                    .or(Some("tsql"));
                if let Some(Value::Array(scripts)) = tp.get("scripts") {
                    for script in scripts {
                        let Some(text) = script.get("text") else {
                            continue;
                        };
                        for ctx in ctxs {
                            match refs::text(text, ctx) {
                                Ok(sql) => push_sql(&mut task, sql, dialect),
                                Err(why) => task
                                    .warnings
                                    .push(format!("script is built at run time: {why}")),
                            }
                        }
                    }
                }
            }
            "Lookup" | "GetMetadata" | "Validation" | "Delete" => {
                for ctx in ctxs {
                    self.lookup(a, &mut task, ctx);
                }
            }
            "SqlServerStoredProcedure" | "SqlPoolStoredProcedure" | "StoredProcedure" => {
                self.synapse |= operator == "SqlPoolStoredProcedure";
                if let Some(v) = tp.get("storedProcedureName") {
                    match refs::text(v, &ctxs[0]) {
                        Ok(procedure) => task.procedure = Some(procedure),
                        Err(why) => task
                            .warnings
                            .push(format!("stored procedure name is built at run time: {why}")),
                    }
                }
            }
            "DatabricksNotebook"
            | "SynapseNotebook"
            | "TridentNotebook"
            | "DatabricksSparkPython"
            | "ExecuteWranglingDataflow" => {
                self.synapse |= operator == "SynapseNotebook";
                let path = tp
                    .get("notebookPath")
                    .or_else(|| tp.get("pythonFile"))
                    .or_else(|| tp.get("notebook").and_then(|n| n.get("referenceName")))
                    .or_else(|| tp.get("notebookId"));
                match path.map(|p| refs::text(p, &ctxs[0])) {
                    Some(Ok(notebook)) => task.notebook = Some(notebook),
                    Some(Err(why)) => task
                        .warnings
                        .push(format!("notebook is not a literal: {why}")),
                    None => {}
                }
            }
            "ExecutePipeline" => {
                let reference = tp.get("pipeline");
                match reference.and_then(|p| str_of(p, "referenceName")) {
                    Some(called) => task.calls = Some(called.to_string()),
                    None => task
                        .warnings
                        .push("the pipeline it starts is not named".to_string()),
                }
            }
            "ForEach" => {
                child_ctxs = Vec::new();
                for ctx in ctxs {
                    let items = tp.get("items").map(|i| refs::value(i, ctx));
                    match items {
                        Some(Ok(Value::Array(list))) if !list.is_empty() => {
                            for item in list.into_iter().take(MAX_ITEMS) {
                                child_ctxs.push(Ctx {
                                    item: Some(item),
                                    ..ctx.clone()
                                });
                            }
                        }
                        _ => child_ctxs.push(Ctx {
                            item: None,
                            ..ctx.clone()
                        }),
                    }
                }
                child_ctxs.truncate(MAX_ITEMS);
            }
            "SynapseNotebookActivity" | "SparkJob" | "SparkJobDefinition" => self.synapse = true,
            _ => {}
        }
        task.writes.dedup();
        self.tasks.push(task);
        match operator {
            "ForEach" | "Until" => {
                self.list(tp.get("activities"), Some(name), &child_ctxs, depth + 1)
            }
            "IfCondition" => {
                self.list(
                    tp.get("ifTrueActivities"),
                    Some(name),
                    &child_ctxs,
                    depth + 1,
                );
                self.list(
                    tp.get("ifFalseActivities"),
                    Some(name),
                    &child_ctxs,
                    depth + 1,
                );
            }
            "Switch" => {
                if let Some(Value::Array(cases)) = tp.get("cases") {
                    for case in cases {
                        self.list(case.get("activities"), Some(name), &child_ctxs, depth + 1);
                    }
                }
                self.list(
                    tp.get("defaultActivities"),
                    Some(name),
                    &child_ctxs,
                    depth + 1,
                );
            }
            _ => {}
        }
    }

    /// The table a Copy or Lookup end names: Fabric's inline settings, or the activity's dataset.
    fn endpoint(&self, a: &Value, key: &str, settings: &Value, ctx: &Ctx) -> Result<Table, String> {
        if let Some(inline) = settings.get("datasetSettings") {
            let local = Ctx {
                dataset: Ctx::defaults(inline.get("parameters")),
                ..ctx.clone()
            };
            return refs::table_of(self.factory, inline, None, &local);
        }
        match a.get(key).and_then(|list| list.get(0)) {
            Some(reference) => refs::dataset_table(self.factory, reference, ctx),
            None => Err(format!("it has no {key}")),
        }
    }

    fn copy(&mut self, a: &Value, task: &mut Task, ctx: &Ctx) {
        let tp = a.get("typeProperties").unwrap_or(&Value::Null);
        let source = tp.get("source").unwrap_or(&Value::Null);
        let sink = tp.get("sink").unwrap_or(&Value::Null);
        let source_type = str_of(source, "type").unwrap_or("");
        let mut from = match self.endpoint(a, "inputs", source, ctx) {
            Ok(table) => Some(table),
            Err(why) => {
                task.warnings.push(format!("source: {why}"));
                None
            }
        };
        let query = [
            "sqlReaderQuery",
            "query",
            "oracleReaderQuery",
            "sqlReaderStoredProcedureName",
        ]
        .into_iter()
        .find_map(|key| source.get(key).map(|v| (key, v)));
        if let Some((key, value)) = query {
            if key == "sqlReaderStoredProcedureName" {
                task.warnings.push(
                    "source reads from a stored procedure, whose columns are not followed"
                        .to_string(),
                );
                from = None;
            } else {
                match refs::text(value, ctx) {
                    Ok(sql) if !sql.trim().is_empty() => match query_dialect(source_type) {
                        Some(dialect) => {
                            let id = format!("{}.{}.source", self.pipeline, task.name);
                            let on = from
                                .as_ref()
                                .and_then(|t| t.parts.first().cloned())
                                .unwrap_or_default();
                            from = Some(Table::query(id, sql, Some(dialect)).on(&on));
                        }
                        None => {
                            task.warnings.push(format!(
                                "source query is not SQL that a database reads (a {source_type} query), so it is not followed"
                            ));
                            from = None;
                        }
                    },
                    Ok(_) => {}
                    Err(why) => {
                        task.warnings
                            .push(format!("source query is built at run time: {why}"));
                        from = None;
                    }
                }
            }
        }
        let to = match self.endpoint(a, "outputs", sink, ctx) {
            Ok(table) => Some(table),
            Err(why) => {
                task.warnings.push(format!("sink: {why}"));
                None
            }
        };
        match (from, to) {
            (Some(from), Some(to)) => {
                let flow = copy_flow(from, to, tp.get("translator"), ctx, task);
                if !task.flows.contains(&flow) {
                    task.flows.push(flow);
                }
            }
            (Some(from), None) => task.reads.push(from),
            (None, Some(to)) => task.writes.push(to),
            (None, None) => {}
        }
    }

    fn lookup(&mut self, a: &Value, task: &mut Task, ctx: &Ctx) {
        let tp = a.get("typeProperties").unwrap_or(&Value::Null);
        let source = tp.get("source").unwrap_or(&Value::Null);
        let source_type = str_of(source, "type").unwrap_or("");
        let query = ["sqlReaderQuery", "query"]
            .into_iter()
            .find_map(|k| source.get(k));
        if let Some(value) = query {
            match (refs::text(value, ctx), query_dialect(source_type)) {
                (Ok(sql), Some(dialect)) => push_sql(task, sql, Some(dialect)),
                (Ok(_), None) => task.warnings.push(format!(
                    "query is not SQL that a database reads (a {source_type} query), so it is not followed"
                )),
                (Err(why), _) => task
                    .warnings
                    .push(format!("query is built at run time: {why}")),
            }
            return;
        }
        let reference = tp.get("dataset");
        let found = match (source.get("datasetSettings"), reference) {
            (Some(inline), _) => {
                let local = Ctx {
                    dataset: Ctx::defaults(inline.get("parameters")),
                    ..ctx.clone()
                };
                refs::table_of(self.factory, inline, None, &local)
            }
            (None, Some(r)) => refs::dataset_table(self.factory, r, ctx),
            (None, None) => return,
        };
        match found {
            Ok(table) => {
                if !task.reads.contains(&table) {
                    task.reads.push(table);
                }
            }
            Err(why) => task.warnings.push(why),
        }
    }
}

fn push_sql(task: &mut Task, text: String, dialect: Option<&'static str>) {
    let item = SqlText { text, dialect };
    if !task.sql.contains(&item) {
        task.sql.push(item);
    }
}

fn dependencies(a: &Value) -> Vec<Dependency> {
    let Some(Value::Array(list)) = a.get("dependsOn") else {
        return Vec::new();
    };
    list.iter()
        .filter_map(|d| {
            let task = str_of(d, "activity")?.to_string();
            let on = d
                .get("dependencyConditions")
                .and_then(Value::as_array)
                .map(|c| {
                    c.iter()
                        .filter_map(|v| v.as_str().map(str::to_string))
                        .collect()
                })
                .unwrap_or_default();
            Some(Dependency { task, on })
        })
        .collect()
}

/// One end of a column mapping: a column by its name (or the last steps of its path), or by its
/// place among the columns of its dataset.
enum End {
    Name(String),
    Ordinal(usize),
}

fn mapped_end(end: &Value) -> Option<End> {
    if let Some(name) = str_of(end, "name") {
        return Some(End::Name(name.to_string()));
    }
    if let Some(ordinal) = end.get("ordinal").and_then(Value::as_u64) {
        return usize::try_from(ordinal).ok().map(End::Ordinal);
    }
    let path = str_of(end, "path")?;
    let steps: Vec<&str> = path
        .trim_start_matches('$')
        .split(['[', ']', '.', '\''])
        .filter(|s| !s.is_empty())
        .collect();
    (!steps.is_empty()).then(|| End::Name(steps.join(".")))
}

/// The pairs of (source column, sink column) of a translator, or why they are not known.
fn mappings(translator: &Value, ctx: &Ctx) -> Result<Option<Vec<(End, End)>>, String> {
    let resolved;
    let translator = match translator {
        Value::Null => return Ok(None),
        Value::String(_) => {
            resolved = refs::value(translator, ctx)?;
            &resolved
        }
        Value::Object(o) if o.get("type").and_then(Value::as_str) == Some("Expression") => {
            resolved = refs::value(translator, ctx)?;
            &resolved
        }
        other => other,
    };
    let translator = match translator {
        Value::String(text) => {
            &serde_json::from_str::<Value>(text).map_err(|_| "it is not a mapping".to_string())?
        }
        other => other,
    };
    if let Some(Value::Array(list)) = translator.get("mappings") {
        let mut pairs = Vec::new();
        for entry in list {
            let source = entry.get("source").and_then(mapped_end);
            let sink = entry
                .get("sink")
                .and_then(mapped_end)
                .or_else(|| match &source {
                    Some(End::Name(n)) => Some(End::Name(n.clone())),
                    _ => None,
                });
            if let (Some(source), Some(sink)) = (source, sink) {
                pairs.push((source, sink));
            }
        }
        return Ok(Some(pairs));
    }
    if let Some(Value::String(text)) = translator.get("columnMappings") {
        let pairs = text
            .split(',')
            .filter_map(|pair| {
                let (source, sink) = pair.split_once(':')?;
                Some((
                    End::Name(source.trim().to_string()),
                    End::Name(sink.trim().to_string()),
                ))
            })
            .collect();
        return Ok(Some(pairs));
    }
    Ok(None)
}

/// A column named by its end, among the columns its dataset declares.
fn named_by(end: End, declared: &[String]) -> Result<String, String> {
    match end {
        End::Name(name) => Ok(name),
        End::Ordinal(place) => declared.get(place.wrapping_sub(1)).cloned().ok_or_else(|| {
            format!(
                "column {place} is not among the {} the dataset declares",
                declared.len()
            )
        }),
    }
}

fn copy_flow(
    from: Table,
    to: Table,
    translator: Option<&Value>,
    ctx: &Ctx,
    task: &mut Task,
) -> Flow {
    let mut refs = Refs::default();
    let pairs = match translator.map(|t| mappings(t, ctx)) {
        None | Some(Ok(None)) => None,
        Some(Ok(Some(pairs))) => Some(pairs),
        Some(Err(why)) => {
            task.warnings
                .push(format!("column mapping is built at run time: {why}"));
            return Flow {
                target: to,
                reads: vec![from],
                ..Flow::default()
            };
        }
    };
    let (known, sink_known) = (from.columns.clone(), to.columns.clone());
    let mut auto_map = false;
    let named: Vec<(String, String)> = match pairs {
        Some(pairs) => {
            let mut named = Vec::new();
            for (source, sink) in pairs {
                match (named_by(source, &known), named_by(sink, &sink_known)) {
                    (Ok(source), Ok(sink)) => named.push((source, sink)),
                    (Err(why), _) | (_, Err(why)) => task
                        .warnings
                        .push(format!("a column mapping is not followed: {why}")),
                }
            }
            named
        }
        // A file with no header row has no names to map by: its columns are taken in order.
        None if from.positional => {
            if !known.is_empty() && known.len() == sink_known.len() {
                known
                    .iter()
                    .cloned()
                    .zip(sink_known.iter().cloned())
                    .collect()
            } else {
                task.warnings.push(
                    "the source file has no header row and no translator maps it, and the sink does not declare as many columns, so its columns are not followed"
                        .to_string(),
                );
                Vec::new()
            }
        }
        None if !known.is_empty() => known.iter().map(|c| (c.clone(), c.clone())).collect(),
        None => {
            auto_map = true;
            Vec::new()
        }
    };
    let columns = named
        .iter()
        .map(|(source, sink)| Val::read(refs.intern(0, source), false).column(sink, &refs))
        .collect();
    Flow {
        target: to,
        reads: vec![from],
        columns,
        auto_map,
        ..Flow::default()
    }
}

//! Azure Data Factory, Synapse pipelines and Microsoft Fabric Data Factory, read as the files
//! git keeps them in, and never run.
//!
//! A factory is a folder of JSON resources (`pipeline/`, `dataset/`, `linkedService/`,
//! `dataflow/`, `trigger/`), an ARM template that holds them all, a Synapse workspace folder of
//! the same names, or Fabric's item folders (`<name>.DataPipeline/pipeline-content.json`). Each
//! pipeline becomes a pipeline of tasks, one for each activity; Copy activities and Mapping Data
//! Flows give the tables they write column lineage and formulas, and T-SQL the activities run is
//! handed to the SQL path (see [`crate::plan`]).

mod expr;
mod flow;
mod pipeline;
#[cfg(feature = "python")]
pub mod python;
pub mod refs;
mod script;
#[cfg(test)]
mod tests;

use std::collections::HashMap;

use serde_json::Value;

use crate::plan::{Plan, Trigger};

/// The largest file read; a larger one is a warning.
pub const MAX_BYTES: usize = 64 << 20;

/// One JSON resource of a factory.
#[derive(Debug, Clone)]
pub struct Resource {
    pub name: String,
    pub path: String,
    pub props: Value,
    pub system: &'static str,
}

/// Every resource of a set of files, by kind and name.
#[derive(Debug, Default)]
pub struct Factory {
    pub pipelines: Vec<Resource>,
    pub datasets: HashMap<String, Resource>,
    pub linked: HashMap<String, Resource>,
    pub dataflows: HashMap<String, Resource>,
    pub triggers: Vec<Resource>,
    /// The files a resource was read from.
    pub used: std::collections::BTreeSet<String>,
    /// For each pipeline, the parameters that an Execute Pipeline activity or a trigger passes,
    /// and who passes them: such a parameter runs with that value, not its default.
    pub passed: HashMap<String, HashMap<String, Vec<String>>>,
}

/// Whether a file is one this reader takes: a resource folder's JSON, an ARM template or a
/// Fabric item.
pub fn is_factory_file(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    let mut parts = lower.rsplit('/');
    let file = parts.next().unwrap_or("");
    let folder = parts.next().unwrap_or("");
    if file == ".platform" || file == "pipeline-content.json" {
        // Fabric keeps every kind of item in a folder of its own with a `.platform` file.
        return folder.ends_with(".datapipeline");
    }
    if !file.ends_with(".json") {
        return false;
    }
    file.starts_with("armtemplate")
        || matches!(
            folder,
            "pipeline" | "dataset" | "linkedservice" | "dataflow" | "trigger"
        )
}

fn kind_of_folder(folder: &str) -> Option<&'static str> {
    match folder.to_ascii_lowercase().as_str() {
        "pipeline" => Some("pipelines"),
        "dataset" => Some("datasets"),
        "linkedservice" => Some("linkedservices"),
        "dataflow" => Some("dataflows"),
        "trigger" => Some("triggers"),
        _ => None,
    }
}

/// The last name of an ARM resource: `[concat(parameters('factoryName'), '/Orders')]` is `Orders`.
fn arm_name(name: &str) -> String {
    let literals: Vec<&str> = name.split('\'').skip(1).step_by(2).collect();
    let last = literals.last().copied().unwrap_or(name);
    last.rsplit('/').next().unwrap_or(last).trim().to_string()
}

fn file_stem(path: &str) -> String {
    let file = path.rsplit('/').next().unwrap_or(path);
    file.strip_suffix(".json").unwrap_or(file).to_string()
}

/// A Fabric item's name: its `.platform`'s display name, else its folder's.
fn fabric_name(path: &str, platform: &HashMap<String, String>) -> String {
    let folder = path.rsplit_once('/').map_or("", |(dir, _)| dir);
    if let Some(name) = platform.get(folder) {
        return name.clone();
    }
    let last = folder.rsplit('/').next().unwrap_or(folder);
    last.strip_suffix(".DataPipeline")
        .unwrap_or(last)
        .to_string()
}

/// Whether `props` is the body of a resource of this kind and not some other JSON that sits in a
/// folder of the same name (a JSON Schema in `pipeline/`, a data set in `dataset/`).
fn has_shape(kind: &str, props: &Value) -> bool {
    let Value::Object(map) = props else {
        return false;
    };
    let typed = map.get("type").is_some_and(Value::is_string);
    match kind {
        "pipelines" => map
            .get("activities")
            .and_then(Value::as_array)
            .is_some_and(|list| {
                list.iter().all(|a| {
                    a.get("name").is_some_and(Value::is_string)
                        && a.get("type").is_some_and(Value::is_string)
                })
            }),
        "datasets" => {
            typed && (map.contains_key("linkedServiceName") || map.contains_key("typeProperties"))
        }
        "linkedservices" => typed && map.contains_key("typeProperties"),
        "dataflows" => typed && map.contains_key("typeProperties"),
        "triggers" => {
            map.get("type")
                .and_then(Value::as_str)
                .is_some_and(|t| t.ends_with("Trigger"))
                || map.contains_key("pipelines")
                || map.contains_key("pipeline")
        }
        _ => false,
    }
}

impl Factory {
    fn add(&mut self, kind: &str, resource: Resource) {
        if !has_shape(kind, &resource.props) {
            return;
        }
        if matches!(
            kind,
            "pipelines" | "datasets" | "linkedservices" | "dataflows" | "triggers"
        ) {
            self.used.insert(resource.path.clone());
        }
        match kind {
            "pipelines" => self.pipelines.push(resource),
            "datasets" => {
                self.datasets
                    .entry(resource.name.clone())
                    .or_insert(resource);
            }
            "linkedservices" => {
                self.linked.entry(resource.name.clone()).or_insert(resource);
            }
            "dataflows" => {
                self.dataflows
                    .entry(resource.name.clone())
                    .or_insert(resource);
            }
            "triggers" => self.triggers.push(resource),
            _ => {}
        }
    }
}

/// Reads factory files, given as `(path, text)` in the order of their paths.
pub fn read(files: &[(String, String)]) -> Plan {
    let mut plan = Plan::default();
    let mut factory = Factory::default();
    let mut platform: HashMap<String, String> = HashMap::new();
    for (path, text) in files {
        if path.ends_with(".platform")
            && let Ok(Value::Object(o)) = serde_json::from_str::<Value>(text)
            && let Some(name) = o
                .get("metadata")
                .and_then(|m| m.get("displayName"))
                .and_then(Value::as_str)
        {
            let dir = path.rsplit_once('/').map_or("", |(d, _)| d).to_string();
            platform.insert(dir, name.to_string());
        }
    }
    for (path, text) in files {
        if path.ends_with(".platform") {
            continue;
        }
        // The files are those of folders named for resources, which hold other JSON too (a
        // schema, a data set, a configuration with comments): a file that is not a resource of
        // a factory is not a problem of the repository's, so it is passed over without a word.
        if text.len() > MAX_BYTES
            || !(text.contains("\"properties\"") || text.contains("\"resources\""))
        {
            continue;
        }
        let Ok(value) = serde_json::from_str::<Value>(text) else {
            continue;
        };
        let Value::Object(object) = &value else {
            continue;
        };
        let folder = path.rsplit('/').nth(1).unwrap_or("");
        if let Some(Value::Array(resources)) = object.get("resources") {
            for resource in resources {
                let Some(ty) = resource.get("type").and_then(Value::as_str) else {
                    continue;
                };
                let lower = ty.to_ascii_lowercase();
                let system = if lower.starts_with("microsoft.synapse") {
                    "synapse"
                } else {
                    "adf"
                };
                let kind = lower.rsplit('/').next().unwrap_or("");
                if !(lower.starts_with("microsoft.datafactory")
                    || lower.starts_with("microsoft.synapse"))
                {
                    continue;
                }
                let (Some(name), Some(props)) = (
                    resource.get("name").and_then(Value::as_str),
                    resource.get("properties"),
                ) else {
                    continue;
                };
                factory.add(
                    kind,
                    Resource {
                        name: arm_name(name),
                        path: path.clone(),
                        props: props.clone(),
                        system,
                    },
                );
            }
            continue;
        }
        let Some(props) = object.get("properties") else {
            continue;
        };
        if path.ends_with("pipeline-content.json") {
            factory.add(
                "pipelines",
                Resource {
                    name: fabric_name(path, &platform),
                    path: path.clone(),
                    props: props.clone(),
                    system: "fabric",
                },
            );
            continue;
        }
        let kind = kind_of_folder(folder)
            .or_else(|| props.get("activities").is_some().then_some("pipelines"));
        let Some(kind) = kind else {
            continue;
        };
        // A resource has its name in the file; an unnamed file is not one.
        if object.get("name").and_then(Value::as_str).is_none() {
            continue;
        }
        let name = object
            .get("name")
            .and_then(Value::as_str)
            .map_or_else(|| file_stem(path), str::to_string);
        let system = if path.to_ascii_lowercase().contains("synapse") {
            "synapse"
        } else {
            "adf"
        };
        factory.add(
            kind,
            Resource {
                name,
                path: path.clone(),
                props: props.clone(),
                system,
            },
        );
    }
    factory
        .pipelines
        .sort_by(|a, b| (&a.path, &a.name).cmp(&(&b.path, &b.name)));
    factory.passed = passed_parameters(&factory);
    plan.used = factory.used.iter().cloned().collect();
    for resource in &factory.pipelines {
        plan.pipelines.push(pipeline::read(&factory, resource));
    }
    for resource in &factory.triggers {
        plan.triggers.push(trigger(resource));
    }
    plan
}

/// The pipelines a trigger starts, with the parameters it passes to each.
fn trigger_references(props: &Value) -> Vec<(String, Vec<String>)> {
    let tp = props.get("typeProperties").unwrap_or(&Value::Null);
    let mut out = Vec::new();
    let mut add = |reference: &Value| {
        if let Some(name) = reference
            .get("pipelineReference")
            .unwrap_or(reference)
            .get("referenceName")
            .and_then(Value::as_str)
        {
            let params = reference
                .get("parameters")
                .and_then(Value::as_object)
                .map(|m| m.keys().cloned().collect())
                .unwrap_or_default();
            out.push((name.to_string(), params));
        }
    };
    if let Some(Value::Array(list)) = props.get("pipelines") {
        list.iter().for_each(&mut add);
    }
    if let Some(one) = props.get("pipeline").or_else(|| tp.get("pipeline")) {
        add(one);
    }
    out
}

/// The Execute Pipeline activities of a list, and of the lists inside it.
fn calls_in(list: Option<&Value>, depth: usize, out: &mut Vec<(String, String, Vec<String>)>) {
    let Some(Value::Array(items)) = list else {
        return;
    };
    if depth > 16 {
        return;
    }
    for a in items {
        let tp = a.get("typeProperties").unwrap_or(&Value::Null);
        let name = a.get("name").and_then(Value::as_str).unwrap_or("");
        if a.get("type").and_then(Value::as_str) == Some("ExecutePipeline")
            && let Some(called) = tp
                .get("pipeline")
                .and_then(|p| p.get("referenceName"))
                .and_then(Value::as_str)
        {
            let params = tp
                .get("parameters")
                .and_then(Value::as_object)
                .map(|m| m.keys().cloned().collect())
                .unwrap_or_default();
            out.push((called.to_string(), name.to_string(), params));
        }
        for key in [
            "activities",
            "ifTrueActivities",
            "ifFalseActivities",
            "defaultActivities",
        ] {
            calls_in(tp.get(key), depth + 1, out);
        }
        if let Some(Value::Array(cases)) = tp.get("cases") {
            for case in cases {
                calls_in(case.get("activities"), depth + 1, out);
            }
        }
    }
}

fn passed_parameters(factory: &Factory) -> HashMap<String, HashMap<String, Vec<String>>> {
    let mut passed: HashMap<String, HashMap<String, Vec<String>>> = HashMap::new();
    let mut note = |pipeline: String, params: Vec<String>, who: String| {
        let entry = passed.entry(pipeline).or_default();
        for param in params {
            let list = entry.entry(param).or_default();
            if !list.contains(&who) {
                list.push(who.clone());
            }
        }
    };
    for trigger in &factory.triggers {
        for (pipeline, params) in trigger_references(&trigger.props) {
            note(pipeline, params, format!("trigger {}", trigger.name));
        }
    }
    for resource in &factory.pipelines {
        let mut calls = Vec::new();
        calls_in(resource.props.get("activities"), 0, &mut calls);
        for (called, activity, params) in calls {
            note(called, params, format!("{}.{activity}", resource.name));
        }
    }
    passed
}

fn trigger(resource: &Resource) -> Trigger {
    let props = &resource.props;
    let kind = props
        .get("type")
        .and_then(Value::as_str)
        .unwrap_or("Trigger")
        .to_string();
    let tp = props.get("typeProperties").unwrap_or(&Value::Null);
    let mut pipelines: Vec<String> = Vec::new();
    let mut add = |reference: &Value| {
        if let Some(name) = reference
            .get("pipelineReference")
            .unwrap_or(reference)
            .get("referenceName")
            .and_then(Value::as_str)
        {
            pipelines.push(name.to_string());
        }
    };
    if let Some(Value::Array(list)) = props.get("pipelines") {
        list.iter().for_each(&mut add);
    }
    if let Some(one) = props.get("pipeline").or_else(|| tp.get("pipeline")) {
        add(one);
    }
    let schedule = match kind.as_str() {
        "ScheduleTrigger" | "TumblingWindowTrigger" => {
            let r = tp.get("recurrence").unwrap_or(tp);
            let every = r.get("interval").and_then(Value::as_u64).unwrap_or(1);
            let unit = r.get("frequency").and_then(Value::as_str).unwrap_or("?");
            let mut text = format!("every {every} {}", unit.to_ascii_lowercase());
            if let Some(s) = r.get("schedule") {
                let list = |key: &str| -> Vec<String> {
                    s.get(key)
                        .and_then(Value::as_array)
                        .map(|a| a.iter().map(|v| v.to_string()).collect())
                        .unwrap_or_default()
                };
                let (hours, minutes) = (list("hours"), list("minutes"));
                if !hours.is_empty() {
                    text.push_str(&format!(" at hours {}", hours.join(",")));
                }
                if !minutes.is_empty() {
                    text.push_str(&format!(" minutes {}", minutes.join(",")));
                }
            }
            if kind == "TumblingWindowTrigger" {
                text.push_str(" (tumbling window)");
            }
            text
        }
        other => other.trim_end_matches("Trigger").to_ascii_lowercase() + " event",
    };
    Trigger {
        name: resource.name.clone(),
        path: resource.path.clone(),
        kind,
        schedule,
        pipelines,
    }
}

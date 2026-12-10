//! SSIS packages (`.dtsx`, the 2012 format and later), project connection managers (`.conmgr`)
//! and projects (`.dtproj`), read as XML and never run.
//!
//! A package is a pipeline of its executables, ordered by precedence constraints. A Data Flow
//! task is followed through its components by lineage id: every column of a data flow has one,
//! and a component that makes a column (a derived column, a lookup's copy, an aggregate) gives it
//! the formula of what it reads, so a destination's columns are formulas over the columns of the
//! sources. Script Components are opaque: a warning with their input and output columns.
//!
//! The XML is read with a parser that refuses a DTD, so no entity is declared, expanded or
//! fetched.

mod dataflow;
mod expr;
#[cfg(feature = "python")]
pub mod python;
#[cfg(test)]
mod tests;

use std::collections::{HashMap, HashSet};

use roxmltree::{Document, Node, ParsingOptions};

use crate::plan::{Dependency, Pipeline, Plan, SqlText, Task};

/// The largest file read.
pub const MAX_BYTES: usize = 64 << 20;
/// The most nodes of one document read.
const MAX_NODES: u32 = 4_000_000;
/// How deep containers may nest.
const MAX_DEPTH: usize = 16;

pub fn is_ssis_file(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    [".dtsx", ".conmgr", ".dtproj"]
        .iter()
        .any(|s| lower.ends_with(s))
        || is_project_parameters(&lower)
}

/// `Project.params`, where the parameters of a project are kept.
fn is_project_parameters(lower: &str) -> bool {
    lower.rsplit('/').next() == Some("project.params")
}

/// The folders a file's project may be in, the nearest first: `a/b/c.dtsx` is `a/b`, `a` and the
/// root. What a project holds is read by the packages beneath its folder, and by no other.
fn folders(path: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut at = path.rfind('/');
    while let Some(i) = at {
        out.push(path[..i].to_string());
        at = path[..i].rfind('/');
    }
    out.push(String::new());
    out
}

/// What the projects of a repository hold, by the folder of the file that holds it.
#[derive(Default)]
pub struct Projects {
    conns: HashMap<(String, String), Conn>,
    /// A parameter, with its value, or none when the file holds none a run would use.
    parameters: HashMap<String, Vec<(String, Option<String>)>>,
}

/// A connection manager: what it connects to.
#[derive(Debug, Clone, Default)]
pub struct Conn {
    pub name: String,
    pub kind: String,
    pub connection_string: String,
    /// A property that says where it connects (the string, the server, the catalog) is set by an
    /// expression, so what the file holds is not what a run connects to.
    pub by_expression: bool,
}

impl Conn {
    /// The database the connection names, unless an expression decides it at run time.
    pub fn database(&self) -> Option<String> {
        if self.by_expression {
            return None;
        }
        self.connection_string.split(';').find_map(|pair| {
            let (key, value) = pair.split_once('=')?;
            let key = key.trim().to_ascii_lowercase();
            (key == "initial catalog" || key == "database").then(|| value.trim().to_string())
        })
    }

    pub fn is_file(&self) -> bool {
        self.kind.to_ascii_uppercase().contains("FLATFILE")
    }

    /// Whether a table read through it is a relation of a database.
    pub fn is_relational(&self) -> bool {
        let kind = self.kind.to_ascii_uppercase();
        kind.is_empty()
            || ["OLEDB", "ADO", "ODBC", "SQL"]
                .iter()
                .any(|k| kind.contains(k))
    }
}

/// An attribute by its local name, whatever namespace prefix it has.
pub fn attr<'a>(node: Node<'a, '_>, name: &str) -> Option<&'a str> {
    node.attributes()
        .find(|a| a.name() == name)
        .map(|a| a.value())
}

pub fn elements<'a, 'i>(node: Node<'a, 'i>, name: &'a str) -> impl Iterator<Item = Node<'a, 'i>> {
    node.children()
        .filter(move |c| c.is_element() && c.tag_name().name() == name)
}

pub fn child<'a, 'i>(node: Node<'a, 'i>, name: &str) -> Option<Node<'a, 'i>> {
    node.children()
        .find(|c| c.is_element() && c.tag_name().name() == name)
}

/// The properties of a connection that say where it connects.
const WHERE_PROPERTIES: [&str; 4] = [
    "ConnectionString",
    "InitialCatalog",
    "ServerName",
    "DatabaseName",
];

fn conn_of(node: Node<'_, '_>) -> Conn {
    let inner = child(node, "ObjectData").and_then(|o| child(o, "ConnectionManager"));
    Conn {
        name: attr(node, "ObjectName").unwrap_or("").to_string(),
        kind: attr(node, "CreationName").unwrap_or("").to_string(),
        connection_string: inner
            .and_then(|i| attr(i, "ConnectionString"))
            .unwrap_or("")
            .to_string(),
        by_expression: elements(node, "PropertyExpression")
            .any(|p| attr(p, "Name").is_some_and(|n| WHERE_PROPERTIES.contains(&n))),
    }
}

/// The keys a connection manager is referenced by: its reference id, its id and its name.
fn keys(node: Node<'_, '_>) -> Vec<String> {
    ["refId", "DTSID", "ObjectName"]
        .iter()
        .filter_map(|k| attr(node, k))
        .map(|v| v.trim_end_matches(":external").to_string())
        .collect()
}

/// The parameters of a project (`Project.params`): `$Project::Name`, with its value, or none when
/// the parameter is sensitive or required, so no value in the file is what a run uses.
fn project_parameters(document: &Document<'_>) -> Vec<(String, Option<String>)> {
    let mut out = Vec::new();
    for p in document
        .descendants()
        .filter(|n| n.is_element() && n.tag_name().name() == "Parameter")
    {
        let Some(name) = attr(p, "Name") else {
            continue;
        };
        let property = |wanted: &str| {
            p.descendants()
                .find(|x| {
                    x.is_element()
                        && x.tag_name().name() == "Property"
                        && attr(*x, "Name") == Some(wanted)
                })
                .and_then(|x| x.text())
                .map(str::trim)
        };
        let withheld = matches!(property("Sensitive"), Some("1" | "true" | "True"))
            || matches!(property("Required"), Some("1" | "true" | "True"));
        let value = property("Value")
            .filter(|v| !v.is_empty() && !withheld)
            .map(str::to_string);
        out.push((name.to_string(), value));
    }
    out
}

/// The parameters an Execute Package task assigns, by the package it calls: their value in the
/// child is not its default.
fn assigned_parameters(document: &Document<'_>) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for task in document
        .descendants()
        .filter(|n| n.is_element() && n.tag_name().name() == "ExecutePackageTask")
    {
        let Some(called) = child(task, "PackageName").and_then(|p| p.text()) else {
            continue;
        };
        let called = called.trim().trim_end_matches(".dtsx").to_string();
        for assignment in elements(task, "ParameterAssignment") {
            if let Some(name) = child(assignment, "ParameterName").and_then(|p| p.text()) {
                out.push((called.clone(), name.trim().to_string()));
            }
        }
    }
    out
}

pub fn read(files: &[(String, String)]) -> Plan {
    let mut plan = Plan::default();
    let mut projects = Projects::default();
    for (path, text) in files {
        let lower = path.to_ascii_lowercase();
        let folder = folders(path).swap_remove(0);
        if is_project_parameters(&lower) {
            match parse(path, text) {
                Ok(document) => projects
                    .parameters
                    .entry(folder)
                    .or_default()
                    .extend(project_parameters(&document)),
                Err(why) => plan.warnings.push(format!("{path}: {why}")),
            }
        } else if lower.ends_with(".conmgr") {
            match parse(path, text) {
                Ok(document) => {
                    let root = document.root_element();
                    let conn = conn_of(root);
                    for key in keys(root) {
                        projects.conns.insert((folder.clone(), key), conn.clone());
                    }
                }
                Err(why) => plan.warnings.push(format!("{path}: {why}")),
            }
        }
    }
    let mut documents: Vec<(&String, Document<'_>)> = Vec::new();
    for (path, text) in files {
        if !path.to_ascii_lowercase().ends_with(".dtsx") {
            continue;
        }
        match parse(path, text) {
            Ok(document) => documents.push((path, document)),
            Err(why) => plan.warnings.push(format!("{path}: {why}")),
        }
    }
    let mut passed: HashMap<String, Vec<String>> = HashMap::new();
    for (_, document) in &documents {
        for (called, name) in assigned_parameters(document) {
            passed.entry(called).or_default().push(name);
        }
    }
    for (path, document) in &documents {
        plan.pipelines
            .push(package(path, document, &projects, &passed));
    }
    // Two packages of one name (in two folders) are two pipelines: the path tells them apart.
    let mut seen: HashMap<String, usize> = HashMap::new();
    for p in &plan.pipelines {
        *seen.entry(p.name.clone()).or_default() += 1;
    }
    for p in &mut plan.pipelines {
        if seen.get(&p.name).copied().unwrap_or(0) > 1 {
            p.name = format!("{} ({})", p.name, p.path);
        }
    }
    plan
}

/// A document parsed from `text`.
fn parse<'a>(path: &str, text: &'a str) -> Result<Document<'a>, String> {
    if text.len() > MAX_BYTES {
        return Err(format!("larger than {} MiB, not read", MAX_BYTES >> 20));
    }
    let _ = path;
    let options = ParsingOptions {
        allow_dtd: false,
        nodes_limit: MAX_NODES,
        ..ParsingOptions::default()
    };
    Document::parse_with_options(text, options).map_err(|error| match error {
        roxmltree::Error::DtdDetected => "contains a DTD, which is not read".to_string(),
        other => format!("not valid XML: {other}"),
    })
}

/// What the executables of a package may see of it.
pub struct Package<'a> {
    pub name: String,
    pub conns: HashMap<String, Conn>,
    /// The values a variable or a parameter has in the file, for those that nothing assigns.
    pub variables: HashMap<String, String>,
    /// The variables and parameters something sets while the package runs, and what.
    pub assigned: HashMap<String, String>,
    pub project: &'a Projects,
    /// The folders of the package, nearest first.
    pub folders: Vec<String>,
}

impl Package<'_> {
    pub fn conn(&self, id: &str) -> Option<&Conn> {
        let id = id.trim_end_matches(":external");
        self.conns.get(id).or_else(|| {
            self.folders
                .iter()
                .find_map(|f| self.project.conns.get(&(f.clone(), id.to_string())))
        })
    }

    /// The literal a variable holds in the file, if nothing assigns it.
    pub fn literal(&self, name: &str) -> Option<&str> {
        self.variables
            .get(name)
            .map(String::as_str)
            .filter(|v| !v.trim().is_empty())
    }
}

/// `User::name` for a variable written without its namespace.
fn qualified(name: &str) -> String {
    let name = name.trim();
    if name.contains("::") {
        name.to_string()
    } else {
        format!("User::{name}")
    }
}

/// The variables something sets while a package runs: a loop's variable mappings, the result and
/// output parameter bindings of an Execute SQL task, a script's read-write variables and a for
/// loop's expressions. Each is the task or container that sets it.
fn assigned_variables(root: Node<'_, '_>) -> HashMap<String, String> {
    let mut out: HashMap<String, String> = HashMap::new();
    let mut set = |name: &str, who: String| {
        out.entry(qualified(name))
            .or_insert(format!("set by {who}"));
    };
    for node in root.descendants().filter(|n| n.is_element()) {
        let who = || {
            node.ancestors()
                .find(|a| a.is_element() && a.tag_name().name() == "Executable")
                .and_then(|e| attr(e, "ObjectName"))
                .unwrap_or("a task")
                .to_string()
        };
        match node.tag_name().name() {
            "ForEachVariableMapping" => {
                if let Some(n) = attr(node, "VariableName") {
                    set(n, who());
                }
            }
            "ResultBinding" => {
                if let Some(n) = attr(node, "DtsVariableName") {
                    set(n, who());
                }
            }
            "ParameterBinding" => {
                if attr(node, "ParameterDirection").is_some_and(|d| d != "Input")
                    && let Some(n) = attr(node, "DtsVariableName")
                {
                    set(n, who());
                }
            }
            _ => {}
        }
        if let Some(list) = attr(node, "ReadWriteVariables") {
            list.split(',')
                .filter(|v| !v.trim().is_empty())
                .for_each(|v| set(v, who()));
        }
        if attr(node, "Name") == Some("ReadWriteVariables")
            && let Some(list) = node.text()
        {
            list.split(',')
                .filter(|v| !v.trim().is_empty())
                .for_each(|v| set(v, who()));
        }
        // `@[User::i] = 0` sets i; `@[User::i] == 0` only reads it.
        for key in ["InitExpression", "AssignExpression", "Expression"] {
            let Some(text) = attr(node, key) else {
                continue;
            };
            if key == "Expression" && node.tag_name().name() != "ExpressionTask" {
                continue;
            }
            let mut rest = text;
            while let Some(start) = rest.find("@[") {
                let after = &rest[start + 2..];
                let Some(end) = after.find(']') else { break };
                let tail = after[end + 1..].trim_start();
                if tail.starts_with('=') && !tail.starts_with("==") {
                    set(&after[..end], who());
                }
                rest = &after[end + 1..];
            }
        }
    }
    out
}

fn package(
    path: &str,
    document: &Document<'_>,
    project: &Projects,
    passed: &HashMap<String, Vec<String>>,
) -> Pipeline {
    let root = document.root_element();
    let stem = path
        .rsplit('/')
        .next()
        .unwrap_or(path)
        .trim_end_matches(".dtsx")
        .to_string();
    let name = attr(root, "ObjectName").map_or_else(|| stem.clone(), str::to_string);
    let mut pkg = Package {
        name: name.clone(),
        conns: HashMap::new(),
        variables: HashMap::new(),
        assigned: assigned_variables(root),
        project,
        folders: folders(path),
    };
    // The parameters of the projects around the package, the nearest folder's last.
    for folder in pkg.folders.iter().rev() {
        for (n, value) in project.parameters.get(folder).into_iter().flatten() {
            for key in [format!("$Project::{n}"), format!("Project::{n}")] {
                match value {
                    Some(v) => {
                        pkg.assigned.remove(&key);
                        pkg.variables.insert(key, v.clone());
                    }
                    None => {
                        pkg.variables.remove(&key);
                        pkg.assigned.insert(
                            key,
                            "required or sensitive, so a run is given its value".to_string(),
                        );
                    }
                }
            }
        }
    }
    let mut warnings = Vec::new();
    if let Some(list) = child(root, "ConnectionManagers") {
        for node in elements(list, "ConnectionManager") {
            let conn = conn_of(node);
            if conn.by_expression {
                warnings.push(format!(
                    "connection manager {}: where it connects is set by an expression, so it is not read",
                    conn.name
                ));
            }
            for key in keys(node) {
                pkg.conns.insert(key, conn.clone());
            }
        }
    }
    // A variable declared in two scopes is two variables of one name: neither is known.
    let mut declared: HashMap<String, usize> = HashMap::new();
    let all_variables = || {
        root.descendants()
            .filter(|n| n.is_element() && n.tag_name().name() == "Variable")
    };
    for variable in all_variables() {
        let ns = attr(variable, "Namespace").unwrap_or("User");
        if let Some(n) = attr(variable, "ObjectName") {
            *declared.entry(format!("{ns}::{n}")).or_default() += 1;
        }
    }
    for variable in all_variables() {
        let ns = attr(variable, "Namespace").unwrap_or("User");
        let value = child(variable, "VariableValue")
            .and_then(|v| v.text())
            .unwrap_or("")
            .to_string();
        let is_expression = attr(variable, "EvaluateAsExpression") == Some("True");
        let Some(n) = attr(variable, "ObjectName") else {
            continue;
        };
        let key = format!("{ns}::{n}");
        if declared.get(&key).copied().unwrap_or(0) > 1 {
            pkg.assigned
                .entry(key)
                .or_insert_with(|| "declared in more than one scope".to_string());
        } else if !is_expression {
            pkg.variables.insert(key, value);
        }
    }
    let called_with: Vec<&String> = passed
        .get(&name)
        .into_iter()
        .chain(passed.get(&stem))
        .flatten()
        .collect();
    for list in ["PackageParameters", "ProjectParameters"] {
        if let Some(parameters) = child(root, list) {
            for p in elements(parameters, "PackageParameter") {
                let value = elements(p, "Property")
                    .find(|x| attr(*x, "Name") == Some("ParameterValue"))
                    .and_then(|x| x.text())
                    .unwrap_or("");
                if let Some(n) = attr(p, "ObjectName") {
                    let why = if called_with.iter().any(|c| c.as_str() == n) {
                        Some("passed by an Execute Package task")
                    } else if attr(p, "Required") == Some("True") {
                        Some("required, so a run is given its value")
                    } else {
                        None
                    };
                    if let Some(why) = why {
                        for key in [format!("$Package::{n}"), format!("Package::{n}")] {
                            pkg.assigned.insert(key, why.to_string());
                        }
                        continue;
                    }
                    pkg.variables
                        .insert(format!("$Package::{n}"), value.to_string());
                    pkg.variables
                        .insert(format!("Package::{n}"), value.to_string());
                }
            }
        }
    }
    for key in pkg.assigned.keys() {
        pkg.variables.remove(key);
    }
    let mut walk = Walk {
        pkg: &pkg,
        counts: HashMap::new(),
        used: HashSet::new(),
        tasks: Vec::new(),
        ids: HashMap::new(),
        warnings: &mut warnings,
    };
    if let Some(list) = child(root, "Executables") {
        for node in list
            .descendants()
            .filter(|n| n.is_element() && n.tag_name().name() == "Executable")
        {
            if let Some(n) = attr(node, "ObjectName") {
                *walk.counts.entry(n.to_string()).or_default() += 1;
            }
        }
        walk.executables(list, None, 0);
    }
    let Walk { mut tasks, ids, .. } = walk;
    let index: HashMap<String, usize> = tasks
        .iter()
        .enumerate()
        .map(|(i, t)| (t.name.clone(), i))
        .collect();
    for constraint in root
        .descendants()
        .filter(|n| n.is_element() && n.tag_name().name() == "PrecedenceConstraint")
    {
        let (Some(from), Some(to)) = (attr(constraint, "From"), attr(constraint, "To")) else {
            continue;
        };
        let (Some(from), Some(to)) = (ids.get(from), ids.get(to)) else {
            continue;
        };
        let on = match attr(constraint, "Value").unwrap_or("0") {
            "1" => "Failure",
            "2" => "Completion",
            _ => "Success",
        };
        if let Some(&at) = index.get(to) {
            tasks[at].depends_on.push(Dependency {
                task: from.clone(),
                on: vec![on.to_string()],
            });
        }
    }
    Pipeline {
        system: "ssis",
        name,
        path: path.to_string(),
        description: attr(root, "Description")
            .filter(|d| !d.is_empty())
            .map(str::to_string),
        folder: None,
        tasks,
        warnings,
    }
}

/// The executables of one package, read in order.
struct Walk<'p, 'a> {
    pkg: &'p Package<'a>,
    /// How many executables bear each name, so a name that repeats is told by its place.
    counts: HashMap<String, usize>,
    used: HashSet<String>,
    tasks: Vec<Task>,
    /// A reference id to the name its task has.
    ids: HashMap<String, String>,
    warnings: &'p mut Vec<String>,
}

impl Walk<'_, '_> {
    /// The task's name: the object name, or when two executables have it, the place they hold.
    fn unique(&mut self, name: &str, ref_id: Option<&str>) -> String {
        let mut chosen = if self.counts.get(name).copied().unwrap_or(0) > 1 {
            match ref_id.and_then(|r| r.split_once('\\')) {
                Some((_, rest)) => rest.replace('\\', "/"),
                None => name.to_string(),
            }
        } else {
            name.to_string()
        };
        let base = chosen.clone();
        let mut n = 1;
        while !self.used.insert(chosen.clone()) {
            n += 1;
            chosen = format!("{base} ({n})");
        }
        chosen
    }

    fn executables(&mut self, list: Node<'_, '_>, parent: Option<&str>, depth: usize) {
        if depth > MAX_DEPTH {
            self.warnings.push(format!(
                "containers nest more than {MAX_DEPTH} deep, the rest are not read"
            ));
            return;
        }
        for node in elements(list, "Executable") {
            let Some(object) = attr(node, "ObjectName") else {
                continue;
            };
            let name = self.unique(object, attr(node, "refId"));
            if let Some(r) = attr(node, "refId") {
                self.ids.insert(r.to_string(), name.clone());
            }
            let kind = attr(node, "ExecutableType")
                .or_else(|| attr(node, "CreationName"))
                .unwrap_or("");
            let mut task = Task {
                name: name.clone(),
                operator: kind.to_string(),
                description: attr(node, "Description")
                    .filter(|d| !d.is_empty())
                    .map(str::to_string),
                parent: parent.map(str::to_string),
                ..Task::default()
            };
            let data = child(node, "ObjectData");
            let lower = kind.to_ascii_lowercase();
            if lower.contains("pipeline") {
                if let Some(pipeline) = data.and_then(|d| child(d, "pipeline")) {
                    dataflow::read(self.pkg, &mut task, pipeline, dataflow::overrides(node));
                }
            } else if lower.contains("executesqltask") {
                sql_task(self.pkg, &mut task, node, data);
            } else if lower.contains("scripttask") {
                task.warnings.push(format!(
                    "Script Task {object} is not read; what it does is not in the lineage"
                ));
            } else if lower.contains("executepackagetask")
                && let Some(called) = data
                    .and_then(|d| child(d, "ExecutePackageTask"))
                    .and_then(|e| child(e, "PackageName"))
                    .and_then(|p| p.text())
            {
                task.calls = Some(called.trim_end_matches(".dtsx").to_string());
            }
            self.tasks.push(task);
            if let Some(inner) = child(node, "Executables") {
                self.executables(inner, Some(&name), depth + 1);
            }
        }
    }
}

/// `?` parameter markers, outside strings, as `NULL`, so the statement reads as SQL.
pub(crate) fn without_markers(sql: &str) -> String {
    let mut out = String::with_capacity(sql.len());
    let mut quote: Option<char> = None;
    for c in sql.chars() {
        match (quote, c) {
            (None, '\'' | '"') => {
                quote = Some(c);
                out.push(c);
            }
            (Some(q), c) if c == q => {
                quote = None;
                out.push(c);
            }
            (None, '?') => out.push_str("NULL"),
            _ => out.push(c),
        }
    }
    out
}

fn sql_task(pkg: &Package<'_>, task: &mut Task, node: Node<'_, '_>, data: Option<Node<'_, '_>>) {
    let Some(sql) = data.and_then(|d| child(d, "SqlTaskData")) else {
        return;
    };
    if elements(node, "PropertyExpression").any(|p| attr(p, "Name") == Some("SqlStatementSource")) {
        task.warnings.push(
            "its SQL is set by a property expression, so the statement in the file is not read"
                .to_string(),
        );
        return;
    }
    let source = attr(sql, "SqlStatementSource").unwrap_or("");
    let text = match attr(sql, "SqlStmtSourceType").unwrap_or("DirectInput") {
        "Variable" => match pkg.literal(source) {
            Some(v) => v.to_string(),
            None => {
                let by = pkg
                    .assigned
                    .get(source)
                    .map_or(String::new(), |who| format!(" ({who})"));
                task.warnings.push(format!(
                    "its SQL is the variable {source}, which holds no literal{by}"
                ));
                return;
            }
        },
        "FileConnection" => {
            task.warnings
                .push("its SQL is in a file connection, which is not read".to_string());
            return;
        }
        _ => source.to_string(),
    };
    if !text.trim().is_empty() {
        task.sql.push(SqlText {
            text: without_markers(&text),
            dialect: Some("tsql"),
        });
    }
}

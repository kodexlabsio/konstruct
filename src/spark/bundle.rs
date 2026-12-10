//! Databricks asset bundles: the jobs and pipelines a bundle declares, and the notebook or file
//! each task and pipeline runs.
//!
//! The YAML is read by the core's reader ([`crate::yaml`]), which refuses what is deeply nested
//! and what aliases expand to too much. Nothing here opens a file: a reference is only text,
//! resolved against the folder of the file that declares it and matched against the files the
//! build has already found, so a path that climbs out of the project, an absolute path or a link
//! names nothing.

use std::borrow::Cow;

use crate::yaml::Limits;
use crate::yaml::compose::{Body, Composer, Document, NodeId};

/// The most jobs, tasks, pipelines and library paths one file may give, so that a file made of
/// aliases cannot make an unbounded result.
const MAX_ITEMS: usize = 20_000;
/// The longest reference or glob read.
const MAX_PATH: usize = 1024;
/// How many `<<` merges are followed from one mapping.
const MAX_MERGE: usize = 8;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Task {
    pub key: String,
    /// `notebook`, `python`, `pipeline`, `sql`, `dbt` or `other`.
    pub kind: &'static str,
    pub path: Option<String>,
    pub pipeline: Option<String>,
    pub depends_on: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Job {
    pub name: String,
    pub tasks: Vec<Task>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Pipeline {
    pub name: String,
    pub paths: Vec<String>,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Bundle {
    pub jobs: Vec<Job>,
    pub pipelines: Vec<Pipeline>,
}

/// Whether a YAML file declares bundle resources: a root `databricks.yml`, or a file with
/// `resources:` that has jobs or pipelines.
pub fn looks_like(text: &str, name: &str) -> bool {
    if matches!(name, "databricks.yml" | "databricks.yaml") {
        return true;
    }
    let mut resources = false;
    let (mut group, mut spark) = (false, false);
    for line in text.lines() {
        let trimmed = line.trim_start();
        if line.starts_with("resources:") {
            resources = true;
        } else if matches!(trimmed, "jobs:" | "pipelines:") {
            group = true;
        } else if trimmed.starts_with("- task_key:")
            || trimmed.starts_with("task_key:")
            || trimmed.starts_with("notebook_path:")
            || trimmed.starts_with("python_file:")
            || trimmed.starts_with("libraries:")
        {
            spark = true;
        }
    }
    resources && group && spark
}

struct Reader<'a, 'd> {
    document: &'d Document<'a>,
    items: std::cell::Cell<usize>,
}

impl<'a> Reader<'a, '_> {
    fn scalar(&self, id: NodeId) -> Option<&str> {
        match &self.document.nodes[id as usize].body {
            Body::Scalar(text) if !text.is_empty() => Some(text),
            _ => None,
        }
    }

    fn sequence(&self, id: NodeId) -> &[NodeId] {
        match &self.document.nodes[id as usize].body {
            Body::Sequence(items) => items,
            _ => &[],
        }
    }

    /// The pairs of a mapping with its `<<` merges, nearest first, a key once.
    fn entries(&self, id: NodeId) -> Vec<(NodeId, NodeId)> {
        let mut out: Vec<(NodeId, NodeId)> = Vec::new();
        let mut seen: std::collections::HashSet<&str> = std::collections::HashSet::new();
        let mut pending = vec![id];
        let mut merged = 0;
        while let Some(next) = pending.pop() {
            let Body::Mapping(pairs) = &self.document.nodes[next as usize].body else {
                continue;
            };
            for &(key, value) in pairs {
                if self.scalar(key) == Some("<<") {
                    merged += 1;
                    if merged > MAX_MERGE {
                        continue;
                    }
                    match &self.document.nodes[value as usize].body {
                        Body::Mapping(_) => pending.push(value),
                        Body::Sequence(items) => pending.extend(items.iter().rev()),
                        Body::Scalar(_) => {}
                    }
                } else if self.scalar(key).is_none_or(|name| seen.insert(name)) {
                    out.push((key, value));
                }
            }
        }
        out
    }

    fn get(&self, id: NodeId, name: &str) -> Option<NodeId> {
        self.entries(id)
            .into_iter()
            .find(|(key, _)| self.scalar(*key) == Some(name))
            .map(|(_, value)| value)
    }

    fn text(&self, id: NodeId, name: &str) -> Option<String> {
        let found = self.get(id, name)?;
        self.scalar(found)
            .filter(|t| t.len() <= MAX_PATH)
            .map(str::to_owned)
    }

    fn spend(&self) -> bool {
        self.items.set(self.items.get() + 1);
        self.items.get() <= MAX_ITEMS
    }

    fn task(&self, item: NodeId) -> Option<Task> {
        let key = self.text(item, "task_key")?;
        let depends_on = self
            .get(item, "depends_on")
            .map(|d| {
                self.sequence(d)
                    .iter()
                    .filter_map(|x| self.text(*x, "task_key"))
                    .collect()
            })
            .unwrap_or_default();
        let nested = |kind: &str| self.get(item, kind);
        let (kind, path, pipeline) = if let Some(n) = nested("notebook_task") {
            ("notebook", self.text(n, "notebook_path"), None)
        } else if let Some(n) = nested("spark_python_task") {
            ("python", self.text(n, "python_file"), None)
        } else if let Some(n) = nested("pipeline_task") {
            let reference = self.text(n, "pipeline_id").unwrap_or_default();
            ("pipeline", None, pipeline_reference(&reference))
        } else if let Some(n) = nested("sql_task") {
            let file = self.get(n, "file");
            ("sql", file.and_then(|f| self.text(f, "path")), None)
        } else if nested("dbt_task").is_some() {
            ("dbt", None, None)
        } else {
            ("other", None, None)
        };
        Some(Task {
            key,
            kind,
            path,
            pipeline,
            depends_on,
        })
    }
}

/// `NAME` of `${resources.pipelines.NAME.id}`.
fn pipeline_reference(text: &str) -> Option<String> {
    let rest = text.split("${resources.pipelines.").nth(1)?;
    let name = rest.split_once(".id}")?.0;
    (!name.is_empty()
        && name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "_-".contains(c)))
    .then(|| name.to_owned())
}

/// The jobs and pipelines of a bundle file's bytes. The error says what is wrong with the YAML.
pub fn read(bytes: &[u8]) -> Result<Bundle, String> {
    let text: Cow<'_, str> = crate::yaml::reader::decode(bytes)
        .map_err(|failure| format!("not valid YAML: {}", failure.problem))?;
    let document = match Composer::new(&text, Limits::DEFAULT, false).single() {
        Ok(Some(document)) => document,
        Ok(None) => return Ok(Bundle::default()),
        Err(failure) => {
            let line = failure.problem_mark.map_or(1, |mark| mark.line + 1);
            return Err(format!("line {line}: not valid YAML: {}", failure.problem));
        }
    };
    let reader = Reader {
        document: &document,
        items: std::cell::Cell::new(0),
    };
    let mut bundle = Bundle::default();
    let Some(resources) = reader.get(document.root, "resources") else {
        return Ok(bundle);
    };
    if let Some(jobs) = reader.get(resources, "jobs") {
        for (name, job) in reader.entries(jobs) {
            let Some(name) = reader.scalar(name).map(str::to_owned) else {
                continue;
            };
            if !reader.spend() {
                break;
            }
            let mut tasks = Vec::new();
            if let Some(list) = reader.get(job, "tasks") {
                for &item in reader.sequence(list) {
                    if !reader.spend() {
                        break;
                    }
                    tasks.extend(reader.task(item));
                }
            }
            bundle.jobs.push(Job { name, tasks });
        }
    }
    if let Some(pipelines) = reader.get(resources, "pipelines") {
        for (name, pipeline) in reader.entries(pipelines) {
            let Some(name) = reader.scalar(name).map(str::to_owned) else {
                continue;
            };
            if !reader.spend() {
                break;
            }
            let mut paths = Vec::new();
            if let Some(libraries) = reader.get(pipeline, "libraries") {
                for &library in reader.sequence(libraries) {
                    if !reader.spend() {
                        break;
                    }
                    for (kind, field) in
                        [("notebook", "path"), ("file", "path"), ("glob", "include")]
                    {
                        if let Some(found) = reader
                            .get(library, kind)
                            .and_then(|n| reader.text(n, field))
                        {
                            paths.push(found);
                        }
                    }
                }
            }
            bundle.pipelines.push(Pipeline { name, paths });
        }
    }
    Ok(bundle)
}

/// `reference` made relative to the project root: joined to `declared_in`'s folder, with `.` and
/// `..` taken out. `None` for an absolute path, a drive, a `\` and a path that climbs out of the
/// root, which name nothing of the project.
pub fn resolve(reference: &str, declared_in: &str) -> Option<String> {
    if reference.is_empty()
        || reference.len() > MAX_PATH
        || reference.contains(['\0', '\\'])
        || reference.starts_with('/')
        || reference.as_bytes().get(1) == Some(&b':')
        || reference.starts_with('~')
    {
        return None;
    }
    let mut parts: Vec<&str> = declared_in
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    parts.pop();
    for part in reference.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                parts.pop()?;
            }
            other => parts.push(other),
        }
    }
    (!parts.is_empty()).then(|| parts.join("/"))
}

/// The most distinct glob patterns one index matches: each is tried against every file.
const MAX_GLOBS: usize = 256;

/// The files a bundle's references can name, indexed once: a reference that is not a glob finds
/// its files by a lookup, not by a scan of every file.
#[derive(Debug, Default)]
pub struct FileIndex {
    files: Vec<String>,
    /// Each path, and each path without its extension, with the files it stands for.
    by_name: std::collections::HashMap<String, Vec<usize>>,
    globs: std::collections::HashMap<String, Vec<usize>>,
}

impl FileIndex {
    pub fn new(files: Vec<String>) -> Self {
        let mut by_name: std::collections::HashMap<String, Vec<usize>> =
            std::collections::HashMap::new();
        for (index, file) in files.iter().enumerate() {
            let stem = file.rsplit_once('.').map_or(file.as_str(), |s| s.0);
            by_name.entry(file.clone()).or_default().push(index);
            if stem != file {
                by_name.entry(stem.to_owned()).or_default().push(index);
            }
        }
        Self {
            files,
            by_name,
            globs: std::collections::HashMap::new(),
        }
    }

    /// The files `reference`, declared in `declared_in`, names, in the order they were given.
    /// `Err` where the references hold more distinct globs than one index matches.
    pub fn matches(&mut self, reference: &str, declared_in: &str) -> Result<Vec<String>, String> {
        let Some(wanted) = resolve(reference, declared_in) else {
            return Ok(Vec::new());
        };
        let mut found: Vec<usize> = if wanted.contains(['*', '?']) {
            if let Some(done) = self.globs.get(&wanted) {
                done.clone()
            } else {
                if self.globs.len() >= MAX_GLOBS {
                    return Err(format!("more than {MAX_GLOBS} distinct patterns"));
                }
                let matched = glob(&wanted).map_or_else(Vec::new, |glob| {
                    (0..self.files.len())
                        .filter(|i| glob.is_match(&self.files[*i]))
                        .collect()
                });
                self.globs.insert(wanted, matched.clone());
                matched
            }
        } else {
            self.by_name.get(&wanted).cloned().unwrap_or_default()
        };
        found.sort_unstable();
        found.dedup();
        Ok(found.into_iter().map(|i| self.files[i].clone()).collect())
    }
}

/// A reference with `*`, `**` and `?` as a pattern over whole paths.
fn glob(wanted: &str) -> Option<regex::Regex> {
    let mut pattern = String::from("^");
    let mut chars = wanted.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '*' if chars.peek() == Some(&'*') => {
                chars.next();
                pattern.push_str(".*");
            }
            '*' => pattern.push_str("[^/]*"),
            '?' => pattern.push_str("[^/]"),
            other => pattern.push_str(&regex::escape(&other.to_string())),
        }
    }
    pattern.push('$');
    regex::Regex::new(&pattern).ok()
}

/// The files among `candidates` (paths from the project root) that `reference` names, given the
/// file that declares it. A notebook is named without its extension, and a glob (`*`, `**`, `?`)
/// may end a library.
pub fn matches(reference: &str, declared_in: &str, candidates: &[String]) -> Vec<String> {
    FileIndex::new(candidates.to_vec())
        .matches(reference, declared_in)
        .unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    const BUNDLE: &str = "\
bundle:
  name: demo
resources:
  jobs:
    nightly:
      tasks:
        - task_key: load
          notebook_task:
            notebook_path: ./src/load.py
        - task_key: run_pipe
          depends_on:
            - task_key: load
          pipeline_task:
            pipeline_id: ${resources.pipelines.silver.id}
  pipelines:
    silver:
      libraries:
        - notebook:
            path: ./pipes/a
        - glob:
            include: ./pipes/**
";

    #[test]
    fn jobs_tasks_and_pipelines_are_read() {
        let bundle = read(BUNDLE.as_bytes()).unwrap();
        assert_eq!(bundle.jobs.len(), 1);
        let tasks = &bundle.jobs[0].tasks;
        assert_eq!(tasks[0].kind, "notebook");
        assert_eq!(tasks[0].path.as_deref(), Some("./src/load.py"));
        assert_eq!(tasks[1].pipeline.as_deref(), Some("silver"));
        assert_eq!(tasks[1].depends_on, vec!["load"]);
        assert_eq!(bundle.pipelines[0].paths, vec!["./pipes/a", "./pipes/**"]);
        assert!(looks_like("", "databricks.yml"));
        assert!(!looks_like("a: 1", "other.yml"));
    }

    #[test]
    fn merge_keys_are_followed() {
        let text = "\
resources:
  jobs:
    a:
      tasks:
        - &t
          task_key: one
          notebook_task: {notebook_path: n}
        - <<: *t
          task_key: two
";
        let bundle = read(text.as_bytes()).unwrap();
        let tasks = &bundle.jobs[0].tasks;
        assert_eq!(tasks[1].key, "two");
        assert_eq!(tasks[1].path.as_deref(), Some("n"));
    }

    #[test]
    fn only_files_that_declare_bundle_resources_are_bundles() {
        assert!(looks_like("bundle: {name: x}\n", "databricks.yml"));
        let include = "resources:\n  jobs:\n    j:\n      tasks:\n        - task_key: a\n";
        assert!(looks_like(include, "jobs.yml"));
        assert!(!looks_like(
            "resources:\n  tasks:\n    - name: build\n",
            "ci.yml"
        ));
        assert!(!looks_like("tasks:\n  - task_key: a\n", "other.yml"));
        assert!(!looks_like(
            "resources:\n  jobs:\n    - run: make\n",
            "ci.yml"
        ));
    }

    #[test]
    fn a_star_does_not_cross_a_directory() {
        let files: Vec<String> = ["src/a.py", "src/deep/b.py"]
            .iter()
            .map(|s| (*s).to_owned())
            .collect();
        assert_eq!(
            matches("src/*.py", "databricks.yml", &files),
            vec!["src/a.py"]
        );
        assert_eq!(matches("src/**", "databricks.yml", &files).len(), 2);
    }

    #[test]
    fn hostile_yaml_is_refused_or_bounded() {
        // Deep nesting.
        let deep = format!("resources: {}1{}\n", "[".repeat(5000), "]".repeat(5000));
        assert!(read(deep.as_bytes()).is_err());
        // A billion laughs: each level holds ten of the one before.
        let mut laughs = String::from("a0: &a0 [x, x, x, x, x, x, x, x, x, x]\n");
        for i in 1..12 {
            let row = format!("*a{}", i - 1);
            laughs.push_str(&format!("a{i}: &a{i} [{}]\n", vec![row; 10].join(", ")));
        }
        laughs.push_str("resources: *a11\n");
        assert!(read(laughs.as_bytes()).is_err());
        // An alias to its own ancestor.
        assert!(read(b"resources: &r\n  jobs: *r\n").is_err());
        // Not YAML, not text.
        assert!(read(b"resources: [\n").is_err());
        assert!(read(&[0xff, 0xfe, 0x00, 0xd8]).is_err());
        // A huge file of jobs gives a bounded result.
        let mut big = String::from("resources:\n  jobs:\n");
        for i in 0..30_000 {
            big.push_str(&format!("    j{i}: {{tasks: []}}\n"));
        }
        let bundle = read(big.as_bytes()).unwrap();
        assert!(bundle.jobs.len() <= MAX_ITEMS);
    }

    #[test]
    fn paths_that_leave_the_project_name_nothing() {
        let files: Vec<String> = [
            "src/load.py",
            "pipes/a.py",
            "pipes/sub/b.sql",
            "top.py",
            "etc/passwd",
        ]
        .iter()
        .map(|s| (*s).to_owned())
        .collect();
        let found = |reference: &str, declared: &str| matches(reference, declared, &files);
        assert_eq!(
            found("./src/load.py", "databricks.yml"),
            vec!["src/load.py"]
        );
        assert_eq!(found("src/load", "databricks.yml"), vec!["src/load.py"]);
        assert_eq!(
            found("../src/load", "resources/jobs.yml"),
            vec!["src/load.py"]
        );
        assert_eq!(
            found("./pipes/**", "databricks.yml"),
            vec!["pipes/a.py", "pipes/sub/b.sql"]
        );
        assert_eq!(found("./pipes/*", "databricks.yml"), vec!["pipes/a.py"]);
        assert!(found("../etc/passwd", "databricks.yml").is_empty());
        assert!(found("../../etc/passwd", "resources/jobs.yml").is_empty());
        assert!(found("/etc/passwd", "databricks.yml").is_empty());
        assert!(found("C:/etc/passwd", "databricks.yml").is_empty());
        assert!(found("~/top", "databricks.yml").is_empty());
        assert!(found("..\\top", "databricks.yml").is_empty());
        assert!(found("a/../../top", "databricks.yml").is_empty());
        assert!(found(&"*".repeat(5000), "databricks.yml").is_empty());
        // A glob that would blow up a backtracking matcher is linear.
        let evil = format!("{}b", "a*".repeat(200));
        assert!(found(&evil, "databricks.yml").is_empty());
    }
}

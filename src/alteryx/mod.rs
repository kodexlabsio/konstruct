//! Alteryx workflows (`.yxmd`), macros (`.yxmc`) and analytic apps (`.yxwz`), read as XML and
//! never run, as the SQL that computes what they write.
//!
//! A workflow is a graph of tools joined at their anchors. Each tool becomes a common table
//! expression over the ones that feed it, and each Output Data tool becomes one
//! `CREATE TABLE ... AS WITH ...` statement. Konstruct's SQL analysis reads those statements as it
//! reads a dbt model, so the written table gets its columns, its column lineage and its formulas
//! from the one implementation. The tools are read by what they hold (see `tools`); the Alteryx
//! expression language is translated by `expr`; a tool that is not read (Python, R, Run Command,
//! a macro that is not in the repository) is opaque and a warning.

pub mod expr;
#[cfg(feature = "python")]
pub mod python;
mod tools;

use std::collections::{BTreeSet, HashMap};

use roxmltree::{Document, Node};
use serde::Serialize;

use crate::flowsql::sql::{self, Quote};
use crate::xmlin::{self, LIMITS};

/// The most tools of one workflow, macros expanded.
pub const MAX_TOOLS: usize = 20_000;
/// The most SQL one file may make: past it the file is refused, not read in part.
pub const MAX_SQL: usize = 32 << 20;
/// How many macros may nest.
pub const MAX_MACRO_DEPTH: usize = 6;
/// The most macros one workflow may expand.
pub const MAX_MACROS: usize = 200;

/// One table or file a workflow writes: the statement that computes it.
#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct Statement {
    /// The tool's own name for what it writes, for messages.
    pub target: String,
    pub sql: String,
    /// The written columns whose value depends on the order of the rows around it.
    pub row_dependent: Vec<String>,
}

/// A tool that is not read.
#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct Opaque {
    pub tool: String,
    pub plugin: String,
    pub columns: Vec<String>,
}

/// What a workflow file holds.
#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct Flow {
    pub name: String,
    /// `workflow`, `macro` or `app`.
    pub kind: String,
    pub tools: usize,
    /// The SQL dialect the workflow's database connections name, when one does.
    pub dialect: Option<String>,
    pub statements: Vec<Statement>,
    pub warnings: Vec<String>,
    pub opaque: Vec<Opaque>,
    /// The macros it expands, by the file name its tools name.
    pub macros: Vec<String>,
}

/// A column a tool outputs.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Col {
    pub name: String,
    /// Alteryx's own name for the type (`V_String`, `Int32`), when known.
    pub ty: Option<String>,
}

/// What a tool's output anchor carries: the common table expression that holds it and, where
/// known, its columns.
#[derive(Clone, Debug)]
pub(crate) struct Stream {
    pub cte: usize,
    pub cols: Option<Vec<Col>>,
    /// Lower-case names of the columns whose value depends on the order of the rows.
    pub marks: BTreeSet<String>,
}

pub(crate) struct Cte {
    pub name: String,
    pub body: String,
    pub deps: Vec<usize>,
}

pub(crate) struct Tool<'a, 'i> {
    pub id: String,
    /// The plugin, as the file names it.
    pub plugin: String,
    pub node: Node<'a, 'i>,
}

pub(crate) struct Conn {
    pub from: String,
    pub from_anchor: String,
    pub to: String,
    pub to_anchor: String,
    /// The number in the connection's name (`#2`), which is the order a Union reads its inputs in.
    pub order: Option<u32>,
}

/// The streams entering a tool by the anchor's lower-case name, in file order.
pub(crate) type Inputs = HashMap<String, Vec<Stream>>;

pub(crate) struct Gen<'m> {
    pub quote: Quote,
    pub dialect: Option<String>,
    pub ctes: Vec<Cte>,
    pub statements: Vec<Statement>,
    pub warnings: Vec<String>,
    pub opaque: Vec<Opaque>,
    pub macros: Vec<String>,
    pub tools: usize,
    /// The streams a macro being expanded receives, by input name, with the order they came in.
    pub macro_inputs: Vec<(String, Vec<Stream>)>,
    pub macro_outputs: Vec<(String, Stream)>,
    pub macro_files: &'m HashMap<String, String>,
    /// The folder of the document being read, which a macro's relative path is looked for from.
    pub here: String,
    /// The bytes of XML read, workflow and macros, which stop the read at [`MAX_PARSED`].
    pub parsed_bytes: usize,
    pub expanded: usize,
    /// The bytes of SQL made so far, which stop the read at [`MAX_SQL`].
    pub sql_bytes: usize,
    pub over: bool,
}

/// The lower-case last two segments of a plugin name: `AlteryxBasePluginsGui.Formula.Formula`
/// is `formula.formula`.
pub(crate) fn plugin_key(plugin: &str) -> String {
    let parts: Vec<&str> = plugin.split('.').collect();
    let tail = &parts[parts.len().saturating_sub(2)..];
    tail.join(".").to_ascii_lowercase()
}

/// The most XML one file may have read, itself and the macros it expands.
pub const MAX_PARSED: usize = 64 << 20;

/// The folder of a path as `/` separates it, lower case, with nothing for a file at the root.
pub(crate) fn folder_of(path: &str) -> String {
    let path = path.replace('\\', "/").to_ascii_lowercase();
    path.rsplit_once('/')
        .map(|(dir, _)| dir.to_string())
        .unwrap_or_default()
}

/// `a/b/../c` as `a/c`, or nothing when it climbs out of the root.
fn normalise(path: &str) -> Option<String> {
    let mut parts: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                parts.pop()?;
            }
            other => parts.push(other),
        }
    }
    Some(parts.join("/"))
}

/// Which file of the repository a macro tool names.
pub(crate) enum Found {
    One(String),
    Missing,
    Ambiguous(Vec<String>),
}

/// The macro a tool's path names: the file at that path from the document that names it, else the
/// path from the root of the repository, else the one file of that name, and no file when two
/// have it, since either may be the one Alteryx would open.
pub(crate) fn find_macro(files: &HashMap<String, String>, here: &str, path: &str) -> Found {
    let wanted = path.trim().replace('\\', "/").to_ascii_lowercase();
    let absolute = wanted.starts_with('/') || wanted.as_bytes().get(1) == Some(&b':');
    if !absolute {
        let joined = if here.is_empty() {
            wanted.clone()
        } else {
            format!("{here}/{wanted}")
        };
        for candidate in [normalise(&joined), normalise(&wanted)]
            .into_iter()
            .flatten()
        {
            if files.contains_key(&candidate) {
                return Found::One(candidate);
            }
        }
    }
    let name = file_name(path);
    let mut same: Vec<String> = files
        .keys()
        .filter(|k| file_name(k) == name)
        .cloned()
        .collect();
    same.sort();
    match same.len() {
        0 => Found::Missing,
        1 => Found::One(same.remove(0)),
        _ => Found::Ambiguous(same),
    }
}

/// A file name as a macro is looked up by: the part after the last slash, lower case.
pub(crate) fn file_name(path: &str) -> String {
    path.rsplit(['/', '\\'])
        .next()
        .unwrap_or(path)
        .to_ascii_lowercase()
}

/// The name this reader gives an output anchor. Alteryx's own help names the Unique tool's outputs
/// `U` and `D`, and a workflow file may spell them out.
fn anchor_name(anchor: &str) -> String {
    match anchor.to_ascii_lowercase().as_str() {
        "u" => "unique".to_string(),
        "d" | "dupes" | "duplicates" => "duplicate".to_string(),
        other => other.to_string(),
    }
}

/// Reads the workflow in `text`. `macros` holds the text of each macro file of the repository by
/// its lower-case file name.
///
/// # Errors
///
/// The text is not XML within the limits of [`LIMITS`], or is not an Alteryx document.
pub fn read(name: &str, text: &str, macros: &HashMap<String, String>) -> Result<Flow, String> {
    let cleaned = xmlin::clean(text, &LIMITS)?;
    let document = xmlin::parse(&cleaned, &LIMITS)?;
    let root = document.root_element();
    if root.tag_name().name() != "AlteryxDocument" {
        return Err(format!(
            "not an Alteryx document: it starts with <{}>",
            root.tag_name().name()
        ));
    }
    let mut dialect = None;
    for node in document.descendants().filter(|n| n.has_tag_name("File")) {
        let text = node.text().unwrap_or("");
        if let tools::Place::Connection(connection, _) = tools::place(text)
            && let Some(found) = sql::dialect_of(connection)
        {
            dialect = Some(found.to_string());
            break;
        }
    }
    let mut g = Gen {
        quote: sql::quote_style(dialect.as_deref()),
        dialect,
        ctes: Vec::new(),
        statements: Vec::new(),
        warnings: Vec::new(),
        opaque: Vec::new(),
        macros: Vec::new(),
        tools: 0,
        macro_inputs: Vec::new(),
        macro_outputs: Vec::new(),
        macro_files: macros,
        here: folder_of(name),
        parsed_bytes: text.len(),
        expanded: 0,
        sql_bytes: 0,
        over: false,
    };
    g.run(&document, "", 0)?;
    if g.over {
        return Err(format!(
            "the workflow makes more than {} MiB of SQL",
            MAX_SQL >> 20
        ));
    }
    let kind = match () {
        () if name.ends_with(".yxmc") => "macro",
        () if name.ends_with(".yxwz") => "app",
        () => "workflow",
    };
    Ok(Flow {
        name: name.to_string(),
        kind: kind.into(),
        tools: g.tools,
        dialect: g.dialect,
        statements: g.statements,
        warnings: g.warnings,
        opaque: g.opaque,
        macros: g.macros,
    })
}

impl Gen<'_> {
    pub(crate) fn id(&self, name: &str) -> String {
        sql::ident(name, self.quote)
    }

    pub(crate) fn warn(&mut self, message: String) {
        if self.warnings.len() < 200 {
            self.warnings.push(message);
        }
    }

    /// Adds a common table expression and returns its index.
    pub(crate) fn add(&mut self, hint: &str, body: String, deps: Vec<usize>) -> usize {
        let clean: String = hint
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() {
                    c.to_ascii_lowercase()
                } else {
                    '_'
                }
            })
            .collect();
        let name = format!("{clean}_{}", self.ctes.len());
        self.sql_bytes += body.len();
        if self.sql_bytes > MAX_SQL {
            self.over = true;
        }
        self.ctes.push(Cte { name, body, deps });
        self.ctes.len() - 1
    }

    pub(crate) fn name(&self, cte: usize) -> &str {
        &self.ctes[cte].name
    }

    /// The statement that writes `target` from `stream`.
    pub(crate) fn write(&mut self, target_sql: String, label: String, stream: &Stream) {
        let mut needed = BTreeSet::new();
        let mut stack = vec![stream.cte];
        while let Some(at) = stack.pop() {
            if needed.insert(at) {
                stack.extend(self.ctes[at].deps.iter().copied());
            }
        }
        let list = tools::select_list(self, &stream.cols);
        let with: Vec<String> = needed
            .iter()
            .map(|&i| format!("{} AS ({})", self.ctes[i].name, self.ctes[i].body))
            .collect();
        let sql = format!(
            "CREATE TABLE {target_sql} AS WITH {} SELECT {list} FROM {}",
            with.join(", "),
            self.ctes[stream.cte].name
        );
        self.sql_bytes += sql.len();
        if self.sql_bytes > MAX_SQL {
            self.over = true;
            return;
        }
        let row_dependent = stream
            .cols
            .iter()
            .flatten()
            .filter(|c| stream.marks.contains(&c.name.to_lowercase()))
            .map(|c| c.name.clone())
            .collect();
        self.statements.push(Statement {
            target: label,
            sql,
            row_dependent,
        });
    }

    /// Reads one document's tools in the order their connections allow.
    fn run(&mut self, document: &Document, prefix: &str, depth: usize) -> Result<(), String> {
        let tool_nodes: Vec<Tool> = document
            .descendants()
            .filter(|n| {
                n.has_tag_name("Node")
                    && n.attribute("ToolID").is_some()
                    && n.parent()
                        .is_some_and(|p| matches!(p.tag_name().name(), "Nodes" | "ChildNodes"))
            })
            .map(|node| Tool {
                id: format!("{prefix}{}", node.attribute("ToolID").unwrap_or("")),
                plugin: node
                    .children()
                    .find(|c| c.has_tag_name("GuiSettings"))
                    .and_then(|g| g.attribute("Plugin"))
                    .unwrap_or("")
                    .to_string(),
                node,
            })
            .collect();
        self.tools += tool_nodes.len();
        if self.tools > MAX_TOOLS {
            return Err(format!("the workflow has more than {MAX_TOOLS} tools"));
        }
        let index: HashMap<&str, usize> = tool_nodes
            .iter()
            .enumerate()
            .map(|(i, t)| (t.id.as_str(), i))
            .collect();
        let mut conns: Vec<Conn> = Vec::new();
        for c in document
            .descendants()
            .filter(|n| n.has_tag_name("Connection"))
        {
            let (Some(origin), Some(dest)) =
                (xmlin::child(c, "Origin"), xmlin::child(c, "Destination"))
            else {
                continue;
            };
            conns.push(Conn {
                from: format!("{prefix}{}", xmlin::attr(origin, "ToolID")),
                from_anchor: anchor_name(xmlin::attr(origin, "Connection")),
                to: format!("{prefix}{}", xmlin::attr(dest, "ToolID")),
                to_anchor: xmlin::attr(dest, "Connection").to_ascii_lowercase(),
                order: xmlin::attr(c, "name")
                    .trim_start_matches('#')
                    .parse::<u32>()
                    .ok(),
            });
        }
        // Kahn's algorithm, so no recursion follows a chain of tools however long.
        let mut waiting = vec![0usize; tool_nodes.len()];
        let mut after: Vec<Vec<usize>> = vec![Vec::new(); tool_nodes.len()];
        for c in &conns {
            if let (Some(&from), Some(&to)) = (index.get(c.from.as_str()), index.get(c.to.as_str()))
            {
                waiting[to] += 1;
                after[from].push(to);
            }
        }
        let mut ready: Vec<usize> = (0..tool_nodes.len()).filter(|&i| waiting[i] == 0).collect();
        ready.reverse();
        let mut outs: HashMap<(String, String), Stream> = HashMap::new();
        // What each tool makes, by tool, so a connection finds its source without a scan.
        let mut made: HashMap<String, Vec<String>> = HashMap::new();
        let mut into: HashMap<&str, Vec<&Conn>> = HashMap::new();
        let mut from: HashMap<&str, Vec<&Conn>> = HashMap::new();
        for c in &conns {
            into.entry(c.to.as_str()).or_default().push(c);
            from.entry(c.from.as_str()).or_default().push(c);
        }
        let mut done = 0usize;
        while let Some(at) = ready.pop() {
            if self.over {
                return Err(format!(
                    "the workflow makes more than {} MiB of SQL",
                    MAX_SQL >> 20
                ));
            }
            done += 1;
            let tool = &tool_nodes[at];
            let mut inputs: Inputs = HashMap::new();
            let mut incoming: Vec<&Conn> = into
                .get(tool.id.as_str())
                .into_iter()
                .flatten()
                .copied()
                .collect();
            incoming.sort_by_key(|c| c.order.unwrap_or(u32::MAX));
            for c in incoming {
                let found = outs
                    .get(&(c.from.clone(), c.from_anchor.clone()))
                    .or_else(|| {
                        // A tool with one output is read whatever its anchor is called; a macro's
                        // outputs are named by the macro.
                        match made.get(&c.from).map(Vec::as_slice) {
                            Some([only]) => outs.get(&(c.from.clone(), only.clone())),
                            _ => None,
                        }
                    });
                if let Some(stream) = found {
                    inputs
                        .entry(c.to_anchor.clone())
                        .or_default()
                        .push(stream.clone());
                } else if let Some(names) = made.get(&c.from).filter(|n| !n.is_empty()) {
                    // The tool was read and makes no output of that name: the rows are lost, not
                    // passed on, and that is said.
                    self.warn(format!(
                        "the connection from tool {} leaves by an anchor named `{}`, which it has no output of (it makes {}), so it is not followed",
                        c.from,
                        c.from_anchor,
                        names.join(", ")
                    ));
                }
            }
            let wanted: Vec<String> = {
                let mut seen: Vec<String> = Vec::new();
                for c in from.get(tool.id.as_str()).into_iter().flatten() {
                    if !seen.contains(&c.from_anchor) {
                        seen.push(c.from_anchor.clone());
                    }
                }
                seen
            };
            for (anchor, stream) in tools::read_tool(self, tool, inputs, &wanted, depth) {
                made.entry(tool.id.clone())
                    .or_default()
                    .push(anchor.clone());
                outs.insert((tool.id.clone(), anchor), stream);
            }
            for &next in &after[at] {
                waiting[next] -= 1;
                if waiting[next] == 0 {
                    ready.push(next);
                }
            }
        }
        if done < tool_nodes.len() {
            self.warn(format!(
                "{} tools are in a loop of connections and are not read",
                tool_nodes.len() - done
            ));
        }
        Ok(())
    }

    pub(crate) fn expand(&mut self, text: &str, prefix: &str, depth: usize) -> Result<(), String> {
        self.parsed_bytes += text.len();
        if self.parsed_bytes > MAX_PARSED {
            return Err(format!(
                "the workflow and its macros are more than {} MiB of XML",
                MAX_PARSED >> 20
            ));
        }
        let cleaned = xmlin::clean(text, &LIMITS)?;
        let document = xmlin::parse(&cleaned, &LIMITS)?;
        self.run(&document, prefix, depth + 1)
    }
}

#[cfg(test)]
mod tests;

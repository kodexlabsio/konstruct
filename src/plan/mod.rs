//! What the readers of Microsoft's pipeline tools (`crate::adf`, `crate::ssis`) find, in the one
//! shape the build applies: pipelines of tasks, each task's SQL, and the tables each writes with
//! the column lineage and formula of every column.
//!
//! Nothing here runs a pipeline. A column's formula is SQL text in which each column it reads is
//! a token (see [`val`]), so the build can name the column by the relation it resolves to and
//! the formulas compose through the graph as SQL's do.

pub mod val;

use serde::Serialize;

/// Everything read from one set of files.
#[derive(Debug, Default, Serialize, PartialEq)]
pub struct Plan {
    pub pipelines: Vec<Pipeline>,
    pub triggers: Vec<Trigger>,
    /// Problems with a file or a resource that belong to no pipeline.
    pub warnings: Vec<String>,
    /// The files a resource was read from, when the files read are not all of one kind (the JSON
    /// of a repository holds other tools' files in the folders a factory's are in).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub used: Vec<String>,
}

/// A pipeline, or an SSIS package: a graph of tasks.
#[derive(Debug, Default, Serialize, PartialEq)]
pub struct Pipeline {
    /// `adf`, `synapse`, `fabric` or `ssis`.
    pub system: &'static str,
    pub name: String,
    pub path: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub folder: Option<String>,
    pub tasks: Vec<Task>,
    pub warnings: Vec<String>,
}

/// One activity, executable or data flow component group.
#[derive(Debug, Default, Serialize, PartialEq)]
pub struct Task {
    pub name: String,
    /// The activity's type (`Copy`, `ExecuteDataFlow`) or the executable's (`Microsoft.Pipeline`).
    pub operator: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    /// The task that contains this one (a ForEach, an If condition, an SSIS sequence).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub parent: Option<String>,
    pub depends_on: Vec<Dependency>,
    /// T-SQL (or the dialect named) the task runs, for the SQL path.
    pub sql: Vec<SqlText>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notebook: Option<String>,
    /// The pipeline an Execute Pipeline activity (or an SSIS Execute Package task) starts.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub calls: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub procedure: Option<String>,
    pub flows: Vec<Flow>,
    /// Tables the task reads or writes that no flow gives columns to.
    pub reads: Vec<Table>,
    pub writes: Vec<Table>,
    pub warnings: Vec<String>,
}

#[derive(Debug, Default, Serialize, PartialEq, Clone)]
pub struct Dependency {
    pub task: String,
    /// `Succeeded`, `Failed`, `Skipped`, `Completed`, or SSIS's `Success`/`Failure`/`Completion`.
    pub on: Vec<String>,
}

#[derive(Debug, Default, Serialize, PartialEq, Clone)]
pub struct SqlText {
    pub text: String,
    /// A dialect sqlglot knows, or none for the project's.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dialect: Option<&'static str>,
}

/// A relation a task reads or writes.
#[derive(Debug, Default, Serialize, PartialEq, Eq, Clone, Hash)]
pub struct Table {
    /// `table` (a relation of a database), `file` (a path in storage) or `query` (the rows of a
    /// SQL command that no relation holds).
    pub kind: &'static str,
    /// The name's parts: `[database, schema, table]` as far as known; for a file, the storage
    /// system, its account and the path; for a query, its identifier.
    pub parts: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sql: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dialect: Option<&'static str>,
    /// Columns known without reading lineage: a dataset's declared schema, a component's outputs.
    pub columns: Vec<String>,
    /// A delimited file with no header row, whose columns are only their places.
    #[serde(skip)]
    pub positional: bool,
}

impl Table {
    pub fn relation(parts: Vec<String>, dialect: Option<&'static str>) -> Table {
        Table {
            kind: "table",
            parts,
            dialect,
            ..Table::default()
        }
    }

    pub fn file(parts: Vec<String>) -> Table {
        Table {
            kind: "file",
            parts,
            ..Table::default()
        }
    }

    /// A query on a connection: the same text on another database is other rows, so the
    /// connection is part of what names it (the parts after the identifier).
    pub fn on(mut self, connection: &str) -> Table {
        self.parts.push(connection.to_string());
        self
    }

    pub fn query(id: String, sql: String, dialect: Option<&'static str>) -> Table {
        Table {
            kind: "query",
            parts: vec![id],
            sql: Some(sql),
            dialect,
            ..Table::default()
        }
    }
}

/// The writes of one sink and the lineage of its columns.
#[derive(Debug, Default, Serialize, PartialEq, Clone)]
pub struct Flow {
    pub target: Table,
    /// The tables the columns read, which `Column::reads` index.
    pub reads: Vec<Table>,
    pub columns: Vec<Column>,
    /// Same-name mapping of every column the source is known to have (a Copy with no mapping).
    pub auto_map: bool,
    /// Columns read to decide rows (a join key, a filter), not to compute a value.
    pub references: Vec<ColumnRead>,
    /// What the flow could not keep, for the task that holds it to say.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub warnings: Vec<String>,
}

#[derive(Debug, Default, Serialize, PartialEq, Clone)]
pub struct Column {
    pub name: String,
    pub reads: Vec<ColumnRead>,
    /// SQL over tokens (see [`val`]) numbering `reads`; none for a plain pass-through of one
    /// column, or a value whose formula is not known.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expression: Option<String>,
    /// `direct` when the column is another column unchanged, else `transformed`.
    pub transform: &'static str,
}

#[derive(Debug, Default, Serialize, PartialEq, Eq, Clone, Hash)]
pub struct ColumnRead {
    /// An index into the flow's `reads`.
    pub table: usize,
    pub column: String,
}

#[derive(Debug, Default, Serialize, PartialEq)]
pub struct Trigger {
    pub name: String,
    pub path: String,
    pub kind: String,
    /// How it fires, in words.
    pub schedule: String,
    pub pipelines: Vec<String>,
}

impl Plan {
    pub fn to_json(&self) -> String {
        serde_json::to_string(self).unwrap_or_else(|_| String::from("{}"))
    }
}

/// The parts of a name such as `[dbo].[a.b]` or `"s"."t"`: split at the dots outside brackets and
/// quotes, with the brackets and quotes taken off.
pub fn name_parts(text: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut current = String::new();
    let mut closing: Option<char> = None;
    for c in text.chars() {
        match (closing, c) {
            (Some(end), c) if c == end => closing = None,
            (Some(_), c) => current.push(c),
            (None, '[') => closing = Some(']'),
            (None, '"') => closing = Some('"'),
            (None, '`') => closing = Some('`'),
            (None, '.') => parts.push(std::mem::take(&mut current)),
            (None, c) => current.push(c),
        }
    }
    parts.push(current);
    parts
        .into_iter()
        .map(|p| p.trim().to_string())
        .filter(|p| !p.is_empty())
        .collect()
}

//! Spark jobs read as the SQL they run: PySpark files (`spark.sql` and the DataFrame API),
//! Databricks notebooks (source files and `.ipynb`), and Delta Live Tables pipelines (Python and
//! SQL). Nothing is imported or run; see [`interp`] for how a DataFrame becomes a query.

pub mod bundle;
pub mod interp;
#[cfg(feature = "python")]
pub mod python;
pub mod sql;

use crate::pysyntax::{Source, parse, with_deep_stack};

/// One SQL statement a job runs, and the line it is on.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Statement {
    pub line: usize,
    pub sql: String,
    /// Whether only the tables it reads and the table it writes are known, not how the columns
    /// of one map to the columns of the other.
    pub table_only: bool,
}

/// A data-quality rule a pipeline puts on a table.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Expectation {
    pub line: usize,
    pub target: String,
    pub name: String,
    pub constraint: String,
    /// `warn`, `drop` or `fail`.
    pub action: String,
}

/// What a change feed (`APPLY CHANGES INTO`, `create_auto_cdc_flow`) says that its statement does
/// not: how its rows are keyed and ordered.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Feed {
    pub line: usize,
    pub target: String,
    pub source: String,
    pub keys: Vec<String>,
    pub sequence: Option<String>,
    pub scd_type: u8,
}

#[derive(Debug, Default)]
pub struct Job {
    pub statements: Vec<Statement>,
    /// `path:line: message` for what could not be read.
    pub problems: Vec<String>,
    pub expectations: Vec<Expectation>,
    pub feeds: Vec<Feed>,
    /// The bytes of SQL emitted so far.
    pub emitted: usize,
    /// The work the reader did, which a test of its cost counts.
    pub steps: usize,
}

const NOTEBOOK: &str = "Databricks notebook source";

/// Whether a file of this kind is worth reading as a Spark job.
pub fn looks_like(path: &str, text: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    if lower.ends_with(".ipynb") {
        // Only what a notebook runs counts, not its outputs: an image in one is base64 text that
        // can hold any word.
        let Ok(notebook) = serde_json::from_str::<serde_json::Value>(text) else {
            return false;
        };
        let code = notebook_code(&notebook);
        return python_markers(&code) || code.contains("%sql") || code.contains("%%sql");
    }
    if lower.ends_with(".sql") {
        // A notebook in SQL with a Python cell is read as the notebook it is.
        return sql::is_pipeline(text)
            || (text.starts_with(&format!("-- {NOTEBOOK}"))
                && text.contains("-- MAGIC %python")
                && python_markers(text));
    }
    python_markers(text)
}

/// The text of the code cells of a notebook.
fn notebook_code(notebook: &serde_json::Value) -> String {
    let mut code = String::new();
    let cells = notebook.get("cells").and_then(|c| c.as_array());
    for cell in cells.into_iter().flatten() {
        if cell.get("cell_type").and_then(|t| t.as_str()) != Some("code") {
            continue;
        }
        match cell.get("source") {
            Some(serde_json::Value::String(s)) => code.push_str(s),
            Some(serde_json::Value::Array(parts)) => {
                parts
                    .iter()
                    .filter_map(|p| p.as_str())
                    .for_each(|p| code.push_str(p));
            }
            _ => {}
        }
        code.push('\n');
    }
    code
}

/// Whether text looks like PySpark that writes something.
fn python_markers(text: &str) -> bool {
    let spark = text.contains("pyspark")
        || text.contains("SparkSession")
        || text.contains(NOTEBOOK)
        || text.contains("spark.sql(")
        || text.contains("spark.read")
        || text.contains("spark.table(")
        || text.contains("import dlt")
        || text.contains("from dlt");
    // The calls of Databricks' pipelines, not those of the library that is also called `dlt`.
    spark
        && [
            ".sql(",
            "saveAsTable",
            "insertInto(",
            "writeTo(",
            ".write",
            "@dlt.table",
            "@dlt.view",
            "@dlt.materialized_view",
            "@dlt.expect",
            "@dlt.append_flow",
            "@dlt.create_",
            "dlt.apply_changes(",
            "dlt.create_auto_cdc_flow(",
            "dlt.create_streaming_table(",
            "apply_changes(",
            "create_auto_cdc_flow(",
            "create_streaming_table(",
            "@dp.",
            "dlt.read",
            "createOrReplaceTempView",
            "toTable(",
            "DeltaTable",
            "MAGIC %sql",
        ]
        .iter()
        .any(|marker| text.contains(marker))
}

/// Reads the file at `path` whose text is `text`.
pub fn read(path: &str, text: &str) -> Job {
    let lower = path.to_ascii_lowercase();
    if lower.ends_with(".ipynb") {
        return read_ipynb(path, text);
    }
    if lower.ends_with(".sql") {
        return read_sql_file(path, text);
    }
    read_python_file(path, text)
}

/// The text with every line replaced by an empty one except those `keep` gives, so that a line
/// of the result is the line of the file.
fn python_of(lines: &[String]) -> String {
    let mut out = lines.join("\n");
    out.push('\n');
    out
}

fn run_python(path: &str, code: String, mut job: Job, cells: Vec<Cell>) -> Job {
    let snowpark = code.to_ascii_lowercase().contains("snowpark");
    let path_owned = path.to_owned();
    let for_cells = cells.clone();
    let read = with_deep_stack(move |stack| {
        let source = Source::new(&code);
        match parse(&source, stack) {
            Err(failure) => {
                let message = if failure.message.contains("nested too deeply") {
                    "expressions are nested too deeply".to_owned()
                } else {
                    failure.message
                };
                Err(format!(
                    "{path_owned}:{}: not valid Python: {message}",
                    failure.line.max(1)
                ))
            }
            Ok(module) => {
                let mut interp = interp::Interp::new(&source, &path_owned, snowpark);
                interp.set_cells(cells);
                interp.run(&module.body);
                Ok(interp.finish())
            }
        }
    });
    match read {
        Ok(found) => {
            job.statements.extend(found.statements);
            job.problems.extend(found.problems);
            job.expectations.extend(found.expectations);
            job.feeds.extend(found.feeds);
            job.steps += found.steps;
            job.emitted += found.emitted;
        }
        Err(problem) => {
            job.problems.push(problem);
            // The SQL cells are still read, one after another.
            let mut views = sql::Views::default();
            for cell in &for_cells {
                sql_cell(path, &cell.text, cell.first_line, &mut job, &mut views);
            }
        }
    }
    job.statements.sort_by_key(|s| s.line);
    job
}

/// A SQL cell of a notebook, read where the notebook's Python reaches it.
#[derive(Debug, Clone)]
pub struct Cell {
    pub first_line: usize,
    pub text: String,
}

/// The name of the call that stands for a SQL cell in the Python a notebook is assembled into.
const CELL_CALL: &str = "__sql_cell__";

/// The most SQL text, in bytes, one file may emit.
const MAX_EMITTED: usize = 32 << 20;
/// The longest statement, in bytes.
const MAX_STATEMENT: usize = 1 << 20;

/// SQL cells and pipeline SQL: the statements, rewritten where they are a pipeline's own syntax.
/// A temporary view is kept in `views` for what runs after it, in Python or in SQL, and is no
/// statement.
pub(crate) fn sql_cell(
    path: &str,
    text: &str,
    first_line: usize,
    job: &mut Job,
    views: &mut sql::Views,
) {
    let before = views.work();
    sql_pieces(path, text, first_line, job, views);
    job.steps += views.work() - before;
}

fn sql_pieces(path: &str, text: &str, first_line: usize, job: &mut Job, views: &mut sql::Views) {
    let pipeline = sql::is_pipeline(text);
    for piece in sql::split(text, first_line) {
        let mut statement = piece.text.clone();
        if pipeline && sql::is_pipeline(&piece.text) {
            let rewritten = sql::rewrite(&piece.text, piece.line);
            job.expectations.extend(rewritten.expectations);
            job.feeds.extend(rewritten.feed);
            if let Some(problem) = rewritten.problem {
                job.problems
                    .push(format!("{path}:{}: {problem}", piece.line));
            }
            match rewritten.sql {
                Some(sql) => statement = sql,
                None => continue,
            }
        } else if pipeline {
            statement = sql::plain_query(&piece.text);
        }
        if let Some(view) = sql::temp_view(&statement) {
            match view.name {
                Some(name) => {
                    if let Err(reason) = views.define(&name, &view.query, view.columns, true) {
                        job.problems
                            .push(format!("{path}:{}: {name}: {reason}", piece.line));
                    }
                }
                None => job.problems.push(format!(
                    "{path}:{}: a temporary view with this name is not read",
                    piece.line
                )),
            }
            continue;
        }
        match views.apply(&statement) {
            Ok(statement) => {
                if statement.len() > MAX_STATEMENT || job.emitted + statement.len() > MAX_EMITTED {
                    job.problems.push(format!(
                        "{path}:{}: a statement too large to read",
                        piece.line
                    ));
                    continue;
                }
                job.emitted += statement.len();
                job.statements.push(Statement {
                    line: piece.line,
                    sql: statement,
                    table_only: false,
                });
            }
            Err(sql::ViewError::Unknown(name)) => job.problems.push(format!(
                "{path}:{}: the temporary view {name} read here is not known at this point, so the statement is not read",
                piece.line
            )),
            Err(sql::ViewError::TooLarge) => job.problems.push(format!(
                "{path}:{}: a statement too large to read",
                piece.line
            )),
        }
    }
}

/// A SQL file's own statements, with views of its own.
fn add_sql(path: &str, text: &str, first_line: usize, job: &mut Job) {
    let mut views = sql::Views::default();
    sql_cell(path, text, first_line, job, &mut views);
}

fn read_python_file(path: &str, text: &str) -> Job {
    let source = crate::pysyntax::universal_newlines(text).into_owned();
    let job = Job::default();
    let mut cells: Vec<Cell> = Vec::new();
    let mut code = source.clone();
    if source.starts_with(&format!("# {NOTEBOOK}")) || source.contains("# MAGIC %sql") {
        // A `%sql` cell of a notebook exported as source: its lines are comments to Python, and
        // its first line stands for the cell, which is read where Python reaches it.
        let lines: Vec<&str> = source.split('\n').collect();
        let mut out: Vec<String> = lines.iter().map(|l| (*l).to_owned()).collect();
        let mut i = 0;
        while i < lines.len() {
            if lines[i].trim() == "# MAGIC %sql" {
                let start = i + 1;
                let mut body = Vec::new();
                let at = i;
                i += 1;
                while i < lines.len() && lines[i].starts_with("# MAGIC") {
                    body.push(
                        lines[i]
                            .strip_prefix("# MAGIC")
                            .unwrap_or("")
                            .strip_prefix(' ')
                            .unwrap_or(""),
                    );
                    i += 1;
                }
                out[at] = format!("{CELL_CALL}({})", cells.len());
                cells.push(Cell {
                    first_line: start + 1,
                    text: body.join("\n"),
                });
            } else {
                i += 1;
            }
        }
        code = out.join("\n");
    }
    run_python(path, code, job, cells)
}

fn read_sql_file(path: &str, text: &str) -> Job {
    let source = crate::pysyntax::universal_newlines(text).into_owned();
    let mut job = Job::default();
    if !source.starts_with(&format!("-- {NOTEBOOK}")) {
        add_sql(path, &source, 1, &mut job);
        return job;
    }
    // A notebook in SQL: cells between `-- COMMAND ----------`, some of them `-- MAGIC %python`.
    let lines: Vec<&str> = source.split('\n').collect();
    let mut python: Vec<String> = vec![String::new(); lines.len()];
    let mut any_python = false;
    let mut sql_cells: Vec<Cell> = Vec::new();
    let mut start = 0;
    let mut cells = Vec::new();
    for (index, line) in lines.iter().enumerate() {
        if line.trim().starts_with("-- COMMAND ----------") {
            cells.push((start, index));
            start = index + 1;
        }
    }
    cells.push((start, lines.len()));
    for (from, to) in cells {
        let cell = &lines[from..to];
        let first = cell.iter().position(|l| !l.trim().is_empty());
        let magic = |l: &str| l.trim_start().starts_with("-- MAGIC");
        match first.map(|i| (i, cell[i].trim())) {
            Some((i, "-- MAGIC %python")) => {
                any_python = true;
                for (offset, l) in cell.iter().enumerate().skip(i + 1) {
                    if magic(l) {
                        let code = l.trim_start().strip_prefix("-- MAGIC").unwrap_or("");
                        python[from + offset] = code.strip_prefix(' ').unwrap_or(code).to_owned();
                    }
                }
            }
            Some((i, head)) if head.starts_with("-- MAGIC") => {
                let _ = i;
            }
            Some(_) => {
                let body: Vec<&str> = cell
                    .iter()
                    .copied()
                    .take_while(|l| !l.trim().starts_with("-- COMMAND"))
                    .collect();
                python[from + first.unwrap_or(0)] = format!("{CELL_CALL}({})", sql_cells.len());
                sql_cells.push(Cell {
                    first_line: from + 1,
                    text: body.join("\n"),
                });
            }
            None => {}
        }
    }
    if any_python {
        return run_python(path, python_of(&python), job, sql_cells);
    }
    let mut views = sql::Views::default();
    for cell in &sql_cells {
        sql_cell(path, &cell.text, cell.first_line, &mut job, &mut views);
    }
    job
}

fn read_ipynb(path: &str, text: &str) -> Job {
    let mut job = Job::default();
    let Ok(notebook) = serde_json::from_str::<serde_json::Value>(text) else {
        job.problems
            .push(format!("{path}:1: not a notebook: it is not valid JSON"));
        return job;
    };
    let Some(cells) = notebook.get("cells").and_then(|c| c.as_array()) else {
        return job;
    };
    let mut code: Vec<String> = Vec::new();
    let mut sql_cells: Vec<Cell> = Vec::new();
    for cell in cells {
        if cell.get("cell_type").and_then(|t| t.as_str()) != Some("code") {
            continue;
        }
        let source = match cell.get("source") {
            Some(serde_json::Value::String(s)) => s.clone(),
            Some(serde_json::Value::Array(parts)) => parts
                .iter()
                .filter_map(|p| p.as_str())
                .collect::<Vec<_>>()
                .concat(),
            _ => continue,
        };
        let mut lines: Vec<&str> = source.split('\n').collect();
        let magic = lines.first().map(|l| l.trim().to_ascii_lowercase());
        // `!pip install` and `%pip` are the notebook's own, not Python: the lines stay, empty, so
        // the rest of the cell is read at the line it is on.
        let shell = |l: &&str| {
            let t = l.trim_start();
            if t.starts_with('!') || t.starts_with('%') {
                String::new()
            } else {
                (*l).to_owned()
            }
        };
        match magic.as_deref() {
            Some("%sql") | Some("%%sql") => {
                lines.remove(0);
                // The line is that of the notebook's code, with its cells one after another.
                code.push(format!("{CELL_CALL}({})", sql_cells.len()));
                sql_cells.push(Cell {
                    first_line: code.len() + 1,
                    text: lines.join("\n"),
                });
                code.extend(lines.iter().map(|_| String::new()));
            }
            Some(m) if m.starts_with('%') && m != "%python" && m != "%%python" => {
                code.push(String::new());
                code.extend(lines.iter().map(|_| String::new()));
            }
            Some("%python") | Some("%%python") => {
                lines.remove(0);
                code.push(String::new());
                code.extend(lines.iter().map(shell));
            }
            _ => code.extend(lines.iter().map(shell)),
        }
        code.push(String::new());
    }
    run_python(path, python_of(&code), job, sql_cells)
}

#[cfg(test)]
mod tests;

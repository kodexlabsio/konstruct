//! The tools of a workflow, each as a common table expression over the streams that feed it.

use std::collections::{BTreeSet, HashMap, HashSet};

use roxmltree::Node;

use super::expr::{Cx, Ty, translate};
use super::{
    Col, Gen, Inputs, MAX_MACRO_DEPTH, MAX_MACROS, Opaque, Stream, Tool, file_name, plugin_key,
};
use crate::flowsql::sql;
use crate::xmlin::{attr, child, child_text, children};

/// Whether the text before `|||` in a tool's file is a database connection, not a file.
pub(crate) fn is_connection(text: &str) -> bool {
    let lower = text.trim().to_ascii_lowercase();
    const SCHEMES: [&str; 14] = [
        "odbc:",
        "oci:",
        "aka:",
        "sqlserver:",
        "postgresql:",
        "postgres:",
        "snowflake:",
        "redshift:",
        "bigquery:",
        "oledb:",
        "teradata:",
        "mysql:",
        "databricks:",
        "saphana:",
    ];
    SCHEMES.iter().any(|s| lower.starts_with(s))
        || lower.contains("dsn=")
        || lower.contains("driver=")
        || lower.contains("server=")
}

/// Whether text holds a credential: a `key=value;` connection string, a `password=` or `pwd=`, or
/// `user:password@host`. Such text is never kept, quoted or made a name.
pub(crate) fn is_secret(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    let keyed = |word: &str| {
        lower.match_indices(word).any(|(at, _)| {
            let before = lower[..at].chars().next_back();
            let after = lower[at + word.len()..].trim_start();
            before.is_none_or(|c| !c.is_ascii_alphanumeric() && c != '_') && after.starts_with('=')
        })
    };
    let user_at_host = lower.find('@').is_some_and(|at| {
        lower[..at]
            .rfind(':')
            .is_some_and(|colon| !lower[colon..at].contains(['\\', '/']))
    });
    keyed("pwd")
        || keyed("password")
        || keyed("passwd")
        || keyed("secret")
        || keyed("token")
        || user_at_host
        || (lower.contains('=') && lower.contains(';'))
}

/// What the text of an Input or Output Data tool's file names.
pub(crate) enum Place<'a> {
    /// A database, by a connection that is never kept, and the table or query in it.
    Connection(&'a str, &'a str),
    /// A file, by its path.
    Path(&'a str),
    /// Text that is a connection or holds a credential, with nothing that can be kept.
    Refused,
}

/// Anything before `|||` is a connection unless it is a data file (an Excel file and its sheet).
pub(crate) fn place(text: &str) -> Place<'_> {
    const FILES: [&str; 14] = [
        "csv", "txt", "tsv", "xlsx", "xls", "xlsm", "xlsb", "yxdb", "json", "parquet", "avro",
        "xml", "sas7bdat", "dat",
    ];
    let is_file = |p: &str| {
        let p = p.trim();
        !is_secret(p)
            && !is_connection(p)
            && p.rsplit_once('.')
                .is_some_and(|(_, e)| FILES.contains(&e.to_ascii_lowercase().as_str()))
    };
    match text.split_once("|||") {
        Some((connection, _)) if is_file(connection) => Place::Path(connection.trim()),
        Some((connection, rest)) if connection.trim().is_empty() => {
            if is_secret(rest) || is_connection(rest) {
                Place::Refused
            } else {
                Place::Path(rest.trim())
            }
        }
        Some((connection, rest)) => {
            if is_secret(rest) {
                Place::Refused
            } else {
                Place::Connection(connection, rest)
            }
        }
        None if is_secret(text) || is_connection(text) => Place::Refused,
        None => Place::Path(text.trim()),
    }
}

/// `*` when the columns are not known, else the columns by name.
pub(crate) fn select_list(g: &Gen, cols: &Option<Vec<Col>>) -> String {
    match cols {
        Some(cols) if !cols.is_empty() => cols
            .iter()
            .map(|c| g.id(&c.name))
            .collect::<Vec<_>>()
            .join(", "),
        _ => "*".into(),
    }
}

fn config<'a, 'i>(node: Node<'a, 'i>) -> Option<Node<'a, 'i>> {
    child(node, "Properties").and_then(|p| child(p, "Configuration"))
}

/// The fields Alteryx recorded for an output anchor.
fn meta_cols(node: Node, anchor: Option<&str>) -> Option<Vec<Col>> {
    let properties = child(node, "Properties")?;
    let mut found: Option<Vec<Col>> = None;
    for meta in children(properties, "MetaInfo") {
        let name = attr(meta, "connection");
        let Some(info) = child(meta, "RecordInfo") else {
            continue;
        };
        let cols: Vec<Col> = children(info, "Field")
            .map(|f| Col {
                name: attr(f, "name").to_string(),
                ty: Some(attr(f, "type").to_string()).filter(|t| !t.is_empty()),
            })
            .collect();
        if anchor.is_some_and(|a| name.eq_ignore_ascii_case(a)) {
            return Some(cols);
        }
        if found.is_none()
            && (anchor.is_none() || name.is_empty() || name.eq_ignore_ascii_case("output"))
        {
            found = Some(cols);
        }
    }
    found
}

fn ty_of(col: &Col) -> Ty {
    match col.ty.as_deref().map(str::to_ascii_lowercase).as_deref() {
        Some("v_string" | "string" | "wstring" | "v_wstring") => Ty::Str,
        Some("byte" | "int16" | "int32" | "int64" | "float" | "double" | "fixeddecimal") => Ty::Num,
        Some("bool") => Ty::Bool,
        _ => Ty::Unknown,
    }
}

fn first<'a>(inputs: &'a Inputs, anchor: &str) -> Option<&'a Stream> {
    inputs.get(anchor).and_then(|v| v.first()).or_else(|| {
        // A tool whose anchor is named otherwise has one input all the same: the first by name.
        inputs
            .iter()
            .min_by_key(|(k, _)| k.as_str())
            .and_then(|(_, v)| v.first())
    })
}

fn find<'a>(cols: &'a [Col], name: &str) -> Option<&'a Col> {
    cols.iter().find(|c| c.name.eq_ignore_ascii_case(name))
}

fn sql_type(alteryx: &str) -> Option<&'static str> {
    Some(match alteryx.to_ascii_lowercase().as_str() {
        "v_string" | "string" | "wstring" | "v_wstring" => "VARCHAR",
        "byte" => "SMALLINT",
        "int16" => "SMALLINT",
        "int32" => "INT",
        "int64" => "BIGINT",
        "float" => "FLOAT",
        "double" => "DOUBLE",
        "fixeddecimal" => "DECIMAL(19, 4)",
        "bool" => "BOOLEAN",
        "date" => "DATE",
        "datetime" => "TIMESTAMP",
        "time" => "TIME",
        _ => return None,
    })
}

/// Every `[name]` an expression's text mentions.
fn bracketed(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest = text;
    while let Some(open) = rest.find('[') {
        let Some(close) = rest[open..].find(']') else {
            break;
        };
        let name = &rest[open + 1..open + close];
        if !name.to_ascii_lowercase().starts_with("row") || !name.contains(':') {
            out.push(name.to_string());
        } else if let Some((_, field)) = name.split_once(':') {
            out.push(field.trim().to_string());
        }
        rest = &rest[open + close + 1..];
    }
    out
}

pub(crate) fn read_tool(
    g: &mut Gen,
    tool: &Tool,
    inputs: Inputs,
    wanted: &[String],
    depth: usize,
) -> Vec<(String, Stream)> {
    if let Some(path) = child(tool.node, "EngineSettings")
        .map(|e| attr(e, "Macro"))
        .filter(|m| !m.is_empty())
    {
        return macro_tool(g, tool, inputs, wanted, path, depth);
    }
    let key = plugin_key(&tool.plugin);
    let one = |anchor: &str, stream: Option<Stream>| -> Vec<(String, Stream)> {
        stream
            .map(|s| vec![(anchor.to_string(), s)])
            .unwrap_or_default()
    };
    match key.as_str() {
        "dbfileinput.dbfileinput" => one("output", input_data(g, tool)),
        "textinput.textinput" => one("output", text_input(g, tool)),
        "dbfileoutput.dbfileoutput" => {
            output_data(g, tool, &inputs);
            Vec::new()
        }
        "alteryxselect.alteryxselect" => one("output", select(g, tool, &inputs)),
        "action.action" | "updatevalue.updatevalue" => {
            g.warn(format!(
                "tool {} (an app's Action tool) replaces settings of other tools when the app runs, so what is read is the workflow as it is saved",
                tool.id
            ));
            Vec::new()
        }
        "formula.formula" => {
            let count = config(tool.node)
                .and_then(|c| child(c, "FormulaFields"))
                .map_or(0, |f| children(f, "FormulaField").count());
            if count > MAX_FORMULA_FIELDS {
                g.warn(format!(
                    "tool {}: a Formula tool of more than {MAX_FORMULA_FIELDS} fields is not read",
                    tool.id
                ));
                opaque(g, tool, &inputs, wanted)
            } else {
                one("output", formula(g, tool, &inputs))
            }
        }
        "filter.filter" => filter(g, tool, &inputs, false),
        "join.join" => join(g, tool, &inputs),
        "union.union" => one("output", union(g, tool, &inputs)),
        "summarize.summarize" => one("output", summarize(g, tool, &inputs)),
        "unique.unique" => unique(g, tool, &inputs),
        "sort.sort" => one("output", sort(g, tool, &inputs)),
        "sample.sample" => one("output", sample(g, tool, &inputs)),
        "appendfields.appendfields" => one("output", append_fields(g, tool, &inputs)),
        "crosstab.crosstab" => one("output", cross_tab(g, tool, &inputs)),
        "transpose.transpose" => one("output", transpose(g, tool, &inputs)),
        "multirowformula.multirowformula" => one("output", multi_row(g, tool, &inputs)),
        "recordid.recordid" => one("output", record_id(g, tool, &inputs)),
        "macroinput.macroinput" => one("output", macro_input(g, tool)),
        "macrooutput.macrooutput" => {
            if let Some(stream) = first(&inputs, "input") {
                let name =
                    child_text(config(tool.node).unwrap_or(tool.node), "Name").unwrap_or("Output");
                g.macro_outputs
                    .push((name.to_ascii_lowercase(), stream.clone()));
            }
            Vec::new()
        }
        "browse.browse"
        | "browsev2.browsev2"
        | "lockinbrowse.lockinbrowse"
        | "textbox.textbox"
        | "toolcontainer.toolcontainer"
        | "comment.comment"
        | "explorerbox.explorerbox"
        | "annotation.annotation" => Vec::new(),
        // The In-DB tools are `LockInGui.LockIn<Tool>.LockIn<Tool>` in the files Alteryx saves.
        "lockininput.lockininput" => one("output", connect_indb(g, tool)),
        "lockinselect.lockinselect" => one("output", select(g, tool, &inputs)),
        "lockinformula.lockinformula" => one("output", formula_indb(g, tool, &inputs)),
        "lockinfilter.lockinfilter" => filter(g, tool, &inputs, true),
        "lockinwrite.lockinwrite" => {
            output_data(g, tool, &inputs);
            Vec::new()
        }
        _ => opaque(g, tool, &inputs, wanted),
    }
}

fn label(tool: &Tool) -> String {
    let name = tool.plugin.rsplit('.').next().unwrap_or(&tool.plugin);
    if name.is_empty() {
        "unknown".into()
    } else {
        name.to_string()
    }
}

/// A tool Konstruct does not read: its columns are those Alteryx recorded, each passed through
/// from the input of the same name and otherwise computed from all the input's columns by a
/// function that stands for the tool.
fn opaque(g: &mut Gen, tool: &Tool, inputs: &Inputs, wanted: &[String]) -> Vec<(String, Stream)> {
    let tool_label = label(tool);
    // Every input, in the order of its anchor's name, so what is read never depends on a hash.
    let mut anchors: Vec<&String> = inputs.keys().collect();
    anchors.sort();
    let ins: Vec<Stream> = anchors
        .iter()
        .flat_map(|a| inputs[*a].iter().cloned())
        .collect();
    let several = ins.len() > 1;
    let from = ins
        .iter()
        .map(|i| g.name(i.cte).to_string())
        .collect::<Vec<_>>()
        .join(" CROSS JOIN ");
    let mut out = Vec::new();
    let mut reported: Vec<String> = Vec::new();
    for anchor in wanted {
        let cols = meta_cols(tool.node, Some(anchor)).or_else(|| {
            let mut all: Vec<Col> = Vec::new();
            let mut seen: HashSet<String> = HashSet::new();
            for i in &ins {
                for c in i.cols.iter().flatten() {
                    if seen.insert(c.name.to_ascii_lowercase()) {
                        all.push(c.clone());
                    }
                }
            }
            (ins.iter().all(|i| i.cols.is_some()) && !all.is_empty()).then_some(all)
        });
        let body = match (&cols, ins.is_empty()) {
            (Some(cols), false) => {
                let qualified = |g: &Gen, i: &Stream, c: &Col| {
                    if several {
                        format!("{}.{}", g.name(i.cte), g.id(&c.name))
                    } else {
                        g.id(&c.name)
                    }
                };
                let args: Vec<String> = ins
                    .iter()
                    .flat_map(|i| i.cols.iter().flatten().map(move |c| (i, c)))
                    .take(256)
                    .map(|(i, c)| qualified(g, i, c))
                    .collect();
                let items: Vec<String> = cols
                    .iter()
                    .map(|c| {
                        match ins.iter().find_map(|i| {
                            find(i.cols.as_deref().unwrap_or(&[]), &c.name).map(|f| (i, f))
                        }) {
                            Some((i, f)) => {
                                let name = qualified(g, i, f);
                                if several {
                                    format!("{name} AS {}", g.id(&c.name))
                                } else {
                                    name
                                }
                            }
                            None => format!(
                                "ALTERYX_OPAQUE_{}({}) AS {}",
                                tool_label.to_ascii_uppercase(),
                                args.join(", "),
                                g.id(&c.name)
                            ),
                        }
                    })
                    .collect();
                format!("SELECT {} FROM {from}", items.join(", "))
            }
            (Some(cols), true) => {
                let items: Vec<String> = cols
                    .iter()
                    .map(|c| {
                        format!(
                            "ALTERYX_OPAQUE_{}() AS {}",
                            tool_label.to_ascii_uppercase(),
                            g.id(&c.name)
                        )
                    })
                    .collect();
                format!("SELECT {}", items.join(", "))
            }
            (None, false) => format!("SELECT * FROM {from}"),
            (None, true) => continue,
        };
        for c in cols.iter().flatten() {
            if !reported.contains(&c.name) {
                reported.push(c.name.clone());
            }
        }
        let deps = ins.iter().map(|i| i.cte).collect();
        let cte = g.add(&format!("t{}_{anchor}", tool.id), body, deps);
        let mut marks = BTreeSet::new();
        for i in &ins {
            marks.extend(i.marks.iter().cloned());
        }
        out.push((anchor.clone(), Stream { cte, cols, marks }));
    }
    let listed = if reported.is_empty() {
        String::new()
    } else {
        format!("; its columns are {}", reported.join(", "))
    };
    g.warn(format!(
        "tool {} ({}) is not read, so its output is opaque: columns it does not pass through are computed from all the columns it receives{listed}",
        tool.id, tool_label
    ));
    g.opaque.push(Opaque {
        tool: tool.id.clone(),
        plugin: tool.plugin.clone(),
        columns: reported,
    });
    out
}

fn simple_stream(
    g: &mut Gen,
    tool: &Tool,
    anchor: &str,
    body: String,
    input: &Stream,
    cols: Option<Vec<Col>>,
) -> Stream {
    let cte = g.add(&format!("t{}_{anchor}", tool.id), body, vec![input.cte]);
    Stream {
        cte,
        cols,
        marks: input.marks.clone(),
    }
}

fn input_data(g: &mut Gen, tool: &Tool) -> Option<Stream> {
    let cfg = config(tool.node)?;
    let text = child_text(cfg, "File").unwrap_or("");
    let cols = meta_cols(tool.node, None);
    let (_connection, rest) = match place(text) {
        Place::Connection(c, r) => (c, r),
        Place::Path(path) => return file_input(g, tool, path, cols),
        Place::Refused => {
            g.warn(format!(
                "tool {}: an Input Data tool names a connection and no table or query Konstruct reads",
                tool.id
            ));
            return None;
        }
    };
    let body = if sql::is_query(rest) {
        match sql::single_query(rest) {
            Some(query) => query,
            None => {
                g.warn(format!(
                    "tool {}: the query holds more than one statement and is not read",
                    tool.id
                ));
                return None;
            }
        }
    } else if let Some(table) = sql::table_name(rest, g.quote) {
        format!("SELECT {} FROM {table}", select_list(g, &cols))
    } else {
        g.warn(format!(
            "tool {}: the table `{}` is not a name Konstruct reads",
            tool.id,
            rest.trim()
        ));
        return None;
    };
    let cte = g.add(&format!("t{}_output", tool.id), body, Vec::new());
    Some(Stream {
        cte,
        cols,
        marks: BTreeSet::new(),
    })
}

fn file_input(g: &mut Gen, tool: &Tool, path: &str, cols: Option<Vec<Col>>) -> Option<Stream> {
    if path.is_empty() {
        g.warn(format!(
            "tool {}: an Input Data tool names no file or table",
            tool.id
        ));
        return None;
    }
    let extension = path.rsplit('.').next().unwrap_or("").to_ascii_lowercase();
    let format = match extension.as_str() {
        "csv" | "txt" | "tsv" => "csv",
        "xlsx" | "xls" | "xlsm" | "xlsb" => "xlsx",
        "yxdb" | "json" | "parquet" | "avro" | "xml" => extension.as_str(),
        _ => "file",
    };
    let relation = sql::file_relation(format, path, g.quote);
    let body = format!("SELECT {} FROM {relation}", select_list(g, &cols));
    let cte = g.add(&format!("t{}_output", tool.id), body, Vec::new());
    Some(Stream {
        cte,
        cols,
        marks: BTreeSet::new(),
    })
}

fn text_input(g: &mut Gen, tool: &Tool) -> Option<Stream> {
    let cfg = config(tool.node)?;
    let names: Vec<String> = child(cfg, "Fields")
        .map(|f| {
            children(f, "Field")
                .map(|x| attr(x, "name").to_string())
                .collect()
        })
        .unwrap_or_default();
    if names.is_empty() {
        return None;
    }
    let items: Vec<String> = names
        .iter()
        .map(|n| format!("ALTERYX_TEXT_INPUT() AS {}", g.id(n)))
        .collect();
    let cte = g.add(
        &format!("t{}_output", tool.id),
        format!("SELECT {}", items.join(", ")),
        Vec::new(),
    );
    Some(Stream {
        cte,
        cols: Some(
            names
                .into_iter()
                .map(|name| Col { name, ty: None })
                .collect(),
        ),
        marks: BTreeSet::new(),
    })
}

fn output_data(g: &mut Gen, tool: &Tool, inputs: &Inputs) {
    let Some(input) = first(inputs, "input").cloned() else {
        return;
    };
    let Some(cfg) = config(tool.node) else { return };
    let text = child_text(cfg, "File").unwrap_or("");
    let target = match place(text) {
        Place::Connection(_, rest) => {
            sql::table_name(rest, g.quote).map(|t| (t, rest.trim().to_string()))
        }
        Place::Refused => None,
        Place::Path("") => None,
        Place::Path(path) => {
            let extension = path.rsplit('.').next().unwrap_or("").to_ascii_lowercase();
            let format = match extension.as_str() {
                "csv" | "txt" | "tsv" => "csv",
                "xlsx" | "xls" | "xlsm" | "xlsb" => "xlsx",
                "yxdb" | "json" | "parquet" | "avro" | "xml" => extension.as_str(),
                _ => "file",
            };
            Some((sql::file_relation(format, path, g.quote), path.to_string()))
        }
    };
    let target = target.or_else(|| {
        ["TableName", "Table", "FullTableName"]
            .iter()
            .find_map(|n| {
                cfg.descendants()
                    .find(|d| d.has_tag_name(*n))
                    .and_then(|d| d.text())
            })
            .filter(|t| !is_secret(t))
            .and_then(|t| sql::table_name(t, g.quote).map(|s| (s, t.trim().to_string())))
    });
    match target {
        Some((target_sql, label)) => g.write(target_sql, label, &input),
        None => g.warn(format!(
            "tool {}: an Output Data tool names no file or table Konstruct reads",
            tool.id
        )),
    }
}

fn select(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let fields: Vec<Node> = child(cfg, "SelectFields")
        .map(|f| children(f, "SelectField").collect())
        .unwrap_or_default();
    if fields.is_empty() {
        return Some(input);
    }
    let known = input.cols.clone();
    let listed: HashSet<String> = fields
        .iter()
        .map(|f| attr(*f, "field").to_ascii_lowercase())
        .filter(|f| f != "*unknown")
        .collect();
    let mut items = Vec::new();
    let mut out_cols: Vec<Col> = Vec::new();
    let mut marks = BTreeSet::new();
    let mut open = false;
    let known_index = index_of(&known);
    for f in &fields {
        let name = attr(*f, "field");
        let selected = attr(*f, "selected").eq_ignore_ascii_case("true");
        if name.eq_ignore_ascii_case("*unknown") {
            if selected {
                match &known {
                    Some(cols) => {
                        for c in cols
                            .iter()
                            .filter(|c| !listed.contains(&c.name.to_ascii_lowercase()))
                        {
                            items.push(g.id(&c.name));
                            out_cols.push(c.clone());
                            if input.marks.contains(&c.name.to_lowercase()) {
                                marks.insert(c.name.to_lowercase());
                            }
                        }
                    }
                    None => {
                        items.push("*".into());
                        open = true;
                    }
                }
            }
            continue;
        }
        if !selected {
            continue;
        }
        let rename = attr(*f, "rename");
        let out = if rename.is_empty() { name } else { rename };
        let source_col = known.as_deref().and_then(|c| {
            known_index
                .get(&name.to_ascii_lowercase())
                .and_then(|&at| c.get(at))
        });
        if known.is_some() && source_col.is_none() {
            g.warn(format!(
                "tool {}: Select keeps `{name}`, which is not among the fields it receives",
                tool.id
            ));
        }
        let wanted = attr(*f, "type");
        let cast = sql_type(wanted).filter(|_| {
            source_col
                .and_then(|c| c.ty.as_deref())
                .is_none_or(|have| !have.eq_ignore_ascii_case(wanted))
        });
        let base = g.id(name);
        let value = match cast {
            Some(t) => format!("CAST({base} AS {t})"),
            None => base.clone(),
        };
        items.push(if value == g.id(out) {
            value
        } else {
            format!("{value} AS {}", g.id(out))
        });
        out_cols.push(Col {
            name: out.to_string(),
            ty: if wanted.is_empty() {
                source_col.and_then(|c| c.ty.clone())
            } else {
                Some(wanted.to_string())
            },
        });
        if input.marks.contains(&name.to_lowercase()) {
            marks.insert(out.to_lowercase());
        }
    }
    if open
        && fields.iter().any(|f| {
            let name = attr(*f, "field");
            !name.eq_ignore_ascii_case("*unknown")
                && (!attr(*f, "selected").eq_ignore_ascii_case("true")
                    || attr(*f, "rename").ne(name) && !attr(*f, "rename").is_empty())
        })
    {
        g.warn(format!(
            "tool {}: the fields of its input are not known, so a field it drops or renames may still pass through under its own name",
            tool.id
        ));
    }
    if items.is_empty() {
        g.warn(format!("tool {}: Select keeps no field", tool.id));
        return None;
    }
    let body = format!("SELECT {} FROM {}", items.join(", "), g.name(input.cte));
    let mut stream = simple_stream(
        g,
        tool,
        "output",
        body,
        &input,
        if open { None } else { Some(out_cols) },
    );
    stream.marks = marks;
    Some(stream)
}

/// The most fields one Formula tool is read for, and the most stages a chain of fields that read
/// each other is split into. A stage writes every column again, so the stages bound the size of
/// the SQL; a chain deeper than that is read as opaque, with lineage to the fields it starts from.
const MAX_FORMULA_FIELDS: usize = 10_000;
const MAX_STAGES: usize = 64;

fn index_of(cols: &Option<Vec<Col>>) -> HashMap<String, usize> {
    let mut index = HashMap::new();
    for (i, c) in cols.iter().flatten().enumerate() {
        index.entry(c.name.to_ascii_lowercase()).or_insert(i);
    }
    index
}

/// One stage of a Formula tool: the fields computed so far, written beside what the input has.
fn formula_stage(
    g: &mut Gen,
    tool: &Tool,
    input: &Stream,
    pending: &[(String, String)],
    types: &HashMap<String, String>,
    marks: &BTreeSet<String>,
) -> Stream {
    let known: &[Col] = input.cols.as_deref().unwrap_or_default();
    let open = input.cols.is_none();
    let mut items = Vec::new();
    let mut out_cols: Vec<Col> = Vec::new();
    if open {
        items.push("*".to_string());
    }
    let values: HashMap<String, &String> = pending
        .iter()
        .map(|(n, v)| (n.to_ascii_lowercase(), v))
        .collect();
    let mut have: HashSet<String> = HashSet::new();
    for c in known {
        let lower = c.name.to_ascii_lowercase();
        match values.get(&lower) {
            Some(value) => items.push(format!("{value} AS {}", g.id(&c.name))),
            None => items.push(g.id(&c.name)),
        }
        have.insert(lower);
        out_cols.push(c.clone());
    }
    for (name, value) in pending {
        if !have.contains(&name.to_ascii_lowercase()) {
            items.push(format!("{value} AS {}", g.id(name)));
            out_cols.push(Col {
                name: name.clone(),
                ty: types
                    .get(&name.to_lowercase())
                    .cloned()
                    .filter(|t| !t.is_empty()),
            });
        }
    }
    let body = format!("SELECT {} FROM {}", items.join(", "), g.name(input.cte));
    let mut stream = simple_stream(
        g,
        tool,
        "output",
        body,
        input,
        if open { None } else { Some(out_cols) },
    );
    stream.marks = marks.clone();
    stream
}

/// A field that reads one computed earlier in the same tool starts a new stage, so the earlier
/// value is a column and is written once however many fields read it.
fn formula(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let fields: Vec<Node> = child(cfg, "FormulaFields")
        .map(|f| children(f, "FormulaField").collect())
        .unwrap_or_default();
    if fields.is_empty() {
        return Some(input);
    }
    let types: HashMap<String, String> = fields
        .iter()
        .map(|f| {
            (
                attr(*f, "field").to_lowercase(),
                attr(*f, "type").to_string(),
            )
        })
        .collect();
    let quote = g.quote;
    let mut current = input;
    let mut index = index_of(&current.cols);
    let mut pending: Vec<Option<(String, String)>> = Vec::new();
    let mut slot: HashMap<String, usize> = HashMap::new();
    // What each pending field starts from, for a chain too deep to stage.
    let mut starts: HashMap<String, Vec<String>> = HashMap::new();
    let mut stages = 1;
    let mut deep_warned = false;
    let mut marks = current.marks.clone();
    if current.cols.is_none() {
        g.warn(format!(
            "tool {}: the fields of its input are not known, so a field it computes is written beside any field of the same name",
            tool.id
        ));
    }
    for f in &fields {
        if g.over {
            break;
        }
        let name = attr(*f, "field").to_string();
        let lower = name.to_lowercase();
        let text = attr(*f, "expression");
        let names = bracketed(text);
        let mut deep = false;
        if names.iter().any(|n| slot.contains_key(&n.to_lowercase())) {
            if stages < MAX_STAGES {
                let compact: Vec<(String, String)> = pending.drain(..).flatten().collect();
                current = formula_stage(g, tool, &current, &compact, &types, &marks);
                index = index_of(&current.cols);
                slot.clear();
                starts.clear();
                stages += 1;
            } else {
                deep = true;
                if !deep_warned {
                    deep_warned = true;
                    g.warn(format!(
                        "tool {}: from `{name}` the fields read each other more than {MAX_STAGES} steps deep, so each is opaque with lineage to the fields the chain starts from",
                        tool.id
                    ));
                }
            }
        }
        let mut touches = false;
        let mut base: Vec<String> = Vec::new();
        let (value, row) = if deep {
            let mut seen: HashSet<String> = HashSet::new();
            for n in &names {
                match starts.get(&n.to_lowercase()) {
                    Some(from) => base.extend(from.iter().cloned()),
                    None => base.push(n.clone()),
                }
            }
            base.retain(|n| seen.insert(n.to_lowercase()));
            base.truncate(256);
            let args: Vec<String> = base.iter().map(|n| sql::ident(n, quote)).collect();
            (format!("ALTERYX_UNPARSED({})", args.join(", ")), false)
        } else {
            base = names.clone();
            let field = |n: &str| -> Option<(String, Ty)> {
                let at = *index.get(&n.to_ascii_lowercase())?;
                let col = current.cols.as_ref()?.get(at)?;
                Some((sql::ident(n, quote), ty_of(col)))
            };
            let row = |offset: i32, n: &str| {
                format!(
                    "{}({}, {}) OVER ()",
                    if offset < 0 { "LAG" } else { "LEAD" },
                    sql::ident(n, quote),
                    offset.abs()
                )
            };
            let mut cx = Cx {
                quote,
                field: &field,
                row: &row,
                row_dependent: false,
            };
            match translate(text, &mut cx) {
                Ok((sql, _)) => (sql, cx.row_dependent),
                Err(_) => {
                    touches = true;
                    let args: Vec<String> = names.iter().map(|n| sql::ident(n, quote)).collect();
                    (format!("ALTERYX_UNPARSED({})", args.join(", ")), false)
                }
            }
        };
        if touches {
            g.warn(format!("tool {}: the formula for `{name}` is not read; it is opaque with lineage to the fields it names", tool.id));
        }
        let reads_marked = names.iter().any(|n| marks.contains(&n.to_lowercase()));
        if row || reads_marked {
            marks.insert(lower.clone());
        } else {
            marks.remove(&lower);
        }
        if let Some(at) = slot.get(&lower) {
            pending[*at] = None;
        }
        slot.insert(lower.clone(), pending.len());
        starts.insert(lower, base);
        pending.push(Some((name, value)));
    }
    let compact: Vec<(String, String)> = pending.into_iter().flatten().collect();
    Some(formula_stage(g, tool, &current, &compact, &types, &marks))
}

fn formula_indb(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let fields: Vec<Node> = cfg
        .descendants()
        .filter(|n| n.has_tag_name("FormulaField"))
        .collect();
    let known = input.cols.clone().unwrap_or_default();
    let mut items: Vec<String> = vec![if input.cols.is_some() {
        select_list(g, &input.cols)
    } else {
        "*".into()
    }];
    let mut cols = known;
    for f in fields {
        let (name, expression) = (attr(f, "field"), attr(f, "expression"));
        if name.is_empty() || expression.trim().is_empty() {
            continue;
        }
        // In-database formulas are the database's own SQL, taken as written.
        items.push(format!("({expression}) AS {}", g.id(name)));
        cols.push(Col {
            name: name.to_string(),
            ty: None,
        });
    }
    let body = format!("SELECT {} FROM {}", items.join(", "), g.name(input.cte));
    Some(simple_stream(
        g,
        tool,
        "output",
        body,
        &input,
        if input.cols.is_some() {
            Some(cols)
        } else {
            None
        },
    ))
}

fn connect_indb(g: &mut Gen, tool: &Tool) -> Option<Stream> {
    let cfg = config(tool.node)?;
    let text_of = |names: &[&str]| -> Option<String> {
        names.iter().find_map(|n| {
            cfg.descendants()
                .find(|d| d.has_tag_name(*n))
                .and_then(|d| d.text())
                .map(|t| t.trim().to_string())
                .filter(|t| !t.is_empty())
        })
    };
    let cols = meta_cols(tool.node, None);
    let body = if let Some(query) = text_of(&["Query", "SQL", "Sql"]).filter(|q| sql::is_query(q)) {
        sql::single_query(&query)?
    } else if let Some(table) = text_of(&["TableName", "Table", "FullTableName"]).and_then(|t| {
        if sql::is_query(&t) {
            sql::single_query(&t)
        } else {
            sql::table_name(&t, g.quote)
                .map(|n| format!("SELECT {} FROM {n}", select_list(g, &cols)))
        }
    }) {
        table
    } else {
        g.warn(format!(
            "tool {}: Connect In-DB names no table or query Konstruct reads",
            tool.id
        ));
        return None;
    };
    let cte = g.add(&format!("t{}_output", tool.id), body, Vec::new());
    Some(Stream {
        cte,
        cols,
        marks: BTreeSet::new(),
    })
}

fn filter(g: &mut Gen, tool: &Tool, inputs: &Inputs, raw_sql: bool) -> Vec<(String, Stream)> {
    let Some(input) = first(inputs, "input").cloned() else {
        return Vec::new();
    };
    let Some(cfg) = config(tool.node) else {
        return Vec::new();
    };
    let known: Vec<Col> = input.cols.clone().unwrap_or_default();
    let quote = g.quote;
    let expression = child_text(cfg, "Expression").unwrap_or("").to_string();
    let condition = if raw_sql {
        Some(format!("({})", sql::embed(&expression)))
    } else {
        let source = if expression.is_empty() {
            simple_filter(cfg)
        } else {
            expression
        };
        let field = |n: &str| find(&known, n).map(|c| (sql::ident(n, quote), ty_of(c)));
        let row = |_: i32, n: &str| sql::ident(n, quote);
        let mut cx = Cx {
            quote,
            field: &field,
            row: &row,
            row_dependent: false,
        };
        match translate(&source, &mut cx) {
            Ok((sql, _)) => Some(sql),
            Err(error) => {
                g.warn(format!(
                    "tool {}: the filter is not read ({error}); both outputs pass every row",
                    tool.id
                ));
                None
            }
        }
    };
    let list = select_list(g, &input.cols);
    let from = g.name(input.cte).to_string();
    let (yes, no) = match &condition {
        Some(c) => (
            format!("SELECT {list} FROM {from} WHERE {c}"),
            format!("SELECT {list} FROM {from} WHERE NOT ({c})"),
        ),
        None => (
            format!("SELECT {list} FROM {from}"),
            format!("SELECT {list} FROM {from}"),
        ),
    };
    let t = simple_stream(g, tool, "true", yes, &input, input.cols.clone());
    let f = simple_stream(g, tool, "false", no, &input, input.cols.clone());
    vec![("true".into(), t), ("false".into(), f)]
}

/// The Filter tool's basic mode as an expression.
fn simple_filter(cfg: Node) -> String {
    let Some(simple) = child(cfg, "Simple") else {
        return String::new();
    };
    let field = child_text(simple, "Field").unwrap_or("");
    let op = child_text(simple, "Operator").unwrap_or("=");
    let operand = child(simple, "Operands")
        .and_then(|o| child_text(o, "Operand"))
        .unwrap_or("");
    let value = if operand.parse::<f64>().is_ok() {
        operand.to_string()
    } else {
        format!("\"{operand}\"")
    };
    match op {
        "IsNull" => format!("IsNull([{field}])"),
        "IsNotNull" => format!("!IsNull([{field}])"),
        "IsEmpty" => format!("IsEmpty([{field}])"),
        "IsNotEmpty" => format!("!IsEmpty([{field}])"),
        "Contains" => format!("Contains([{field}], {value})"),
        "NotContains" => format!("!Contains([{field}], {value})"),
        "StartsWith" => format!("StartsWith([{field}], {value})"),
        "EndsWith" => format!("EndsWith([{field}], {value})"),
        other => format!("[{field}] {other} {value}"),
    }
}

fn pairs(cfg: Node, side: &str) -> Vec<String> {
    children(cfg, "JoinInfo")
        .find(|j| attr(*j, "connection").eq_ignore_ascii_case(side))
        .map(|j| {
            children(j, "Field")
                .map(|f| attr(f, "field").to_string())
                .collect()
        })
        .unwrap_or_default()
}

/// Items for the output of a tool that combines two streams, from its SelectFields: a field is
/// named by the side's prefix and the field (`Left_name`).
fn sided_items(
    g: &mut Gen,
    fields: &[Node],
    prefixes: [&str; 2],
    aliases: [&str; 2],
    sides: [&Stream; 2],
) -> (Vec<String>, Option<Vec<Col>>, BTreeSet<String>) {
    let known = [sides[0].cols.clone(), sides[1].cols.clone()];
    let mut items = Vec::new();
    let mut cols: Vec<Col> = Vec::new();
    let mut marks = BTreeSet::new();
    let mut open = known[0].is_none() || known[1].is_none();
    let mut taken: HashSet<String> = HashSet::new();
    let mut listed: [HashSet<String>; 2] = [HashSet::new(), HashSet::new()];
    let resolve = |name: &str| -> Option<(usize, String)> {
        for (i, p) in prefixes.iter().enumerate() {
            if name.len() > p.len() && name[..p.len()].eq_ignore_ascii_case(p) {
                return Some((i, name[p.len()..].to_string()));
            }
        }
        for (i, columns) in known.iter().enumerate() {
            if columns.as_deref().is_some_and(|c| find(c, name).is_some()) {
                return Some((i, name.to_string()));
            }
        }
        None
    };
    for f in fields {
        let name = attr(*f, "field");
        if name.eq_ignore_ascii_case("*unknown") {
            continue;
        }
        if let Some((side, base)) = resolve(name) {
            listed[side].insert(base.to_ascii_lowercase());
        }
    }
    for f in fields {
        let name = attr(*f, "field");
        let selected = attr(*f, "selected").eq_ignore_ascii_case("true");
        if name.eq_ignore_ascii_case("*unknown") {
            if !selected {
                continue;
            }
            for side in 0..2 {
                match &known[side] {
                    Some(cs) => {
                        for c in cs
                            .iter()
                            .filter(|c| !listed[side].contains(&c.name.to_ascii_lowercase()))
                        {
                            let mut out = c.name.clone();
                            if side == 1 && taken.contains(&out.to_ascii_lowercase()) {
                                out = format!("{}{}", prefixes[side], c.name);
                            }
                            taken.insert(out.to_ascii_lowercase());
                            items.push(format!(
                                "{}.{} AS {}",
                                aliases[side],
                                g.id(&c.name),
                                g.id(&out)
                            ));
                            cols.push(Col {
                                name: out.clone(),
                                ty: c.ty.clone(),
                            });
                            if sides[side].marks.contains(&c.name.to_lowercase()) {
                                marks.insert(out.to_lowercase());
                            }
                        }
                    }
                    None => items.push(format!("{}.*", aliases[side])),
                }
            }
            continue;
        }
        if !selected {
            continue;
        }
        let Some((side, base)) = resolve(name) else {
            g.warn(format!("a selected field `{name}` is on neither input"));
            continue;
        };
        let rename = attr(*f, "rename");
        let out = if !rename.is_empty() {
            rename.to_string()
        } else if side == 1 && taken.contains(&base.to_ascii_lowercase()) {
            format!("{}{base}", prefixes[side])
        } else {
            base.clone()
        };
        taken.insert(out.to_ascii_lowercase());
        items.push(format!(
            "{}.{} AS {}",
            aliases[side],
            g.id(&base),
            g.id(&out)
        ));
        cols.push(Col {
            name: out.clone(),
            ty: known[side]
                .as_deref()
                .and_then(|c| find(c, &base))
                .and_then(|c| c.ty.clone()),
        });
        if sides[side].marks.contains(&base.to_lowercase()) {
            marks.insert(out.to_lowercase());
        }
    }
    if items.is_empty() && fields.is_empty() {
        for side in 0..2 {
            match &known[side] {
                Some(cs) => {
                    for c in cs {
                        let mut out = c.name.clone();
                        if side == 1 && taken.contains(&out.to_ascii_lowercase()) {
                            out = format!("{}{}", prefixes[side], c.name);
                        }
                        taken.insert(out.to_ascii_lowercase());
                        items.push(format!(
                            "{}.{} AS {}",
                            aliases[side],
                            g.id(&c.name),
                            g.id(&out)
                        ));
                        cols.push(Col {
                            name: out.clone(),
                            ty: c.ty.clone(),
                        });
                        if sides[side].marks.contains(&c.name.to_lowercase()) {
                            marks.insert(out.to_lowercase());
                        }
                    }
                }
                None => {
                    items.push(format!("{}.*", aliases[side]));
                    open = true;
                }
            }
        }
    }
    (items, if open { None } else { Some(cols) }, marks)
}

fn select_fields<'a, 'i>(cfg: Node<'a, 'i>) -> Vec<Node<'a, 'i>> {
    child(cfg, "SelectConfiguration")
        .and_then(|s| child(s, "Configuration"))
        .and_then(|c| child(c, "SelectFields"))
        .map(|f| children(f, "SelectField").collect())
        .unwrap_or_default()
}

fn join(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Vec<(String, Stream)> {
    let (Some(left), Some(right)) = (
        inputs.get("left").and_then(|v| v.first()).cloned(),
        inputs.get("right").and_then(|v| v.first()).cloned(),
    ) else {
        g.warn(format!(
            "tool {}: a Join needs both its inputs connected",
            tool.id
        ));
        return Vec::new();
    };
    let Some(cfg) = config(tool.node) else {
        return Vec::new();
    };
    let (lk, rk) = (pairs(cfg, "Left"), pairs(cfg, "Right"));
    let on: Vec<String> = lk
        .iter()
        .zip(&rk)
        .map(|(l, r)| format!("l.{} = r.{}", g.id(l), g.id(r)))
        .collect();
    let (lname, rname) = (g.name(left.cte).to_string(), g.name(right.cte).to_string());
    let (items, cols, marks) = sided_items(
        g,
        &select_fields(cfg),
        ["Left_", "Right_"],
        ["l", "r"],
        [&left, &right],
    );
    let joined_body = if on.is_empty() {
        g.warn(format!(
            "tool {}: the Join pairs records by position, which is read as a cross join",
            tool.id
        ));
        format!(
            "SELECT {} FROM {lname} AS l CROSS JOIN {rname} AS r",
            items.join(", ")
        )
    } else {
        format!(
            "SELECT {} FROM {lname} AS l INNER JOIN {rname} AS r ON {}",
            items.join(", "),
            on.join(" AND ")
        )
    };
    let cte = g.add(
        &format!("t{}_join", tool.id),
        joined_body,
        vec![left.cte, right.cte],
    );
    let mut out = vec![("join".to_string(), Stream { cte, cols, marks })];
    for (anchor, mine, alias, other, other_alias, keys) in [
        ("left", &left, "l", &right, "r", on.clone()),
        ("right", &right, "r", &left, "l", on),
    ] {
        let cols = mine.cols.clone();
        let list = match &cols {
            Some(cs) if !cs.is_empty() => cs
                .iter()
                .map(|c| format!("{alias}.{}", g.id(&c.name)))
                .collect::<Vec<_>>()
                .join(", "),
            _ => format!("{alias}.*"),
        };
        let (a, b) = (g.name(mine.cte).to_string(), g.name(other.cte).to_string());
        let cond = if keys.is_empty() {
            "TRUE".to_string()
        } else {
            keys.join(" AND ")
        };
        let body = format!(
            "SELECT {list} FROM {a} AS {alias} WHERE NOT EXISTS (SELECT 1 FROM {b} AS {other_alias} WHERE {cond})"
        );
        let cte = g.add(
            &format!("t{}_{anchor}", tool.id),
            body,
            vec![mine.cte, other.cte],
        );
        out.push((
            anchor.to_string(),
            Stream {
                cte,
                cols,
                marks: mine.marks.clone(),
            },
        ));
    }
    out
}

fn union(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let all: Vec<Stream> = inputs.get("input").cloned().or_else(|| {
        inputs
            .iter()
            .min_by_key(|(k, _)| k.as_str())
            .map(|(_, v)| v.clone())
    })?;
    if all.len() == 1 {
        return Some(all[0].clone());
    }
    let by_position = config(tool.node)
        .and_then(|c| child_text(c, "Mode"))
        .is_some_and(|m| m.eq_ignore_ascii_case("ByPos"));
    if config(tool.node)
        .and_then(|c| child_text(c, "Mode"))
        .is_some_and(|m| m.eq_ignore_ascii_case("Manual"))
    {
        g.warn(format!(
            "tool {}: the Union maps its fields by hand, which is read as by name",
            tool.id
        ));
    }
    let deps: Vec<usize> = all.iter().map(|s| s.cte).collect();
    let mut marks = BTreeSet::new();
    for s in &all {
        marks.extend(s.marks.iter().cloned());
    }
    if all.iter().any(|s| s.cols.is_none()) {
        let body = all
            .iter()
            .map(|s| format!("SELECT * FROM {}", g.name(s.cte)))
            .collect::<Vec<_>>()
            .join(" UNION ALL ");
        let cte = g.add(&format!("t{}_output", tool.id), body, deps);
        return Some(Stream {
            cte,
            cols: None,
            marks,
        });
    }
    let mut names: Vec<Col> = Vec::new();
    if by_position {
        names = all[0].cols.clone().unwrap_or_default();
    } else {
        let mut seen: HashSet<String> = HashSet::new();
        for s in &all {
            for c in s.cols.iter().flatten() {
                if seen.insert(c.name.to_ascii_lowercase()) {
                    names.push(c.clone());
                }
            }
        }
    }
    // Only the fields every input has, when the Union is set to output those.
    let common = config(tool.node)
        .and_then(|c| child_text(c, "ByName_OutputMode"))
        .is_some_and(|m| matches!(m.to_ascii_lowercase().as_str(), "subset" | "common"));
    if common && !by_position {
        let indexes: Vec<HashMap<String, usize>> = all.iter().map(|s| index_of(&s.cols)).collect();
        names.retain(|n| {
            let key = n.name.to_ascii_lowercase();
            indexes.iter().all(|ix| ix.contains_key(&key))
        });
    }
    let mut branches = Vec::new();
    for s in &all {
        let have = s.cols.clone().unwrap_or_default();
        let have_index = index_of(&s.cols);
        let items: Vec<String> = names
            .iter()
            .enumerate()
            .map(|(i, out)| {
                let source = if by_position {
                    have.get(i)
                } else {
                    have_index
                        .get(&out.name.to_ascii_lowercase())
                        .and_then(|&at| have.get(at))
                };
                match source {
                    Some(c) => {
                        if c.name == out.name {
                            g.id(&c.name)
                        } else {
                            format!("{} AS {}", g.id(&c.name), g.id(&out.name))
                        }
                    }
                    None => format!("NULL AS {}", g.id(&out.name)),
                }
            })
            .collect();
        branches.push(format!(
            "SELECT {} FROM {}",
            items.join(", "),
            g.name(s.cte)
        ));
    }
    let cte = g.add(
        &format!("t{}_output", tool.id),
        branches.join(" UNION ALL "),
        deps,
    );
    Some(Stream {
        cte,
        cols: Some(names),
        marks,
    })
}

fn summarize(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let fields: Vec<Node> = child(cfg, "SummarizeFields")
        .map(|f| children(f, "SummarizeField").collect())
        .unwrap_or_default();
    let mut items = Vec::new();
    let mut group = Vec::new();
    let mut cols = Vec::new();
    for f in fields {
        let (field, action, rename) = (attr(f, "field"), attr(f, "action"), attr(f, "rename"));
        let x = g.id(field);
        let lower = action.to_ascii_lowercase();
        let default = if lower == "groupby" {
            field.to_string()
        } else {
            format!("{action}_{field}")
        };
        let out = if rename.is_empty() {
            default
        } else {
            rename.to_string()
        };
        let value = match lower.as_str() {
            "groupby" => {
                group.push(x.clone());
                x
            }
            "sum" => format!("SUM({x})"),
            "count" => "COUNT(*)".to_string(),
            "countnonnull" => format!("COUNT({x})"),
            "countdistinct" | "countdistinctnonnull" => format!("COUNT(DISTINCT {x})"),
            "countnull" => format!("SUM(CASE WHEN {x} IS NULL THEN 1 ELSE 0 END)"),
            "min" => format!("MIN({x})"),
            "max" => format!("MAX({x})"),
            "avg" => format!("AVG({x})"),
            "first" | "last" => format!("ALTERYX_{}({x})", action.to_ascii_uppercase()),
            "concat" => format!("STRING_AGG({x}, ',')"),
            "median" => format!("MEDIAN({x})"),
            "var" => format!("VARIANCE({x})"),
            "stddev" => format!("STDDEV({x})"),
            "mode" => format!("MODE({x})"),
            other => format!("ALTERYX_{}({x})", other.to_ascii_uppercase()),
        };
        items.push(if value == g.id(&out) {
            value
        } else {
            format!("{value} AS {}", g.id(&out))
        });
        cols.push(Col {
            name: out,
            ty: None,
        });
    }
    if items.is_empty() {
        return Some(input);
    }
    let mut body = format!("SELECT {} FROM {}", items.join(", "), g.name(input.cte));
    if !group.is_empty() {
        body.push_str(&format!(" GROUP BY {}", group.join(", ")));
    }
    let mut stream = simple_stream(g, tool, "output", body, &input, Some(cols));
    stream.marks = BTreeSet::new();
    Some(stream)
}

fn unique(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Vec<(String, Stream)> {
    let Some(input) = first(inputs, "input").cloned() else {
        return Vec::new();
    };
    let keys: Vec<String> = config(tool.node)
        .and_then(|c| child(c, "UniqueFields"))
        .map(|f| {
            children(f, "Field")
                .map(|x| g.id(attr(x, "field")))
                .collect()
        })
        .unwrap_or_default();
    let list = select_list(g, &input.cols);
    let from = g.name(input.cte).to_string();
    let rank = |test: &str| {
        format!(
            "SELECT {list} FROM {from} QUALIFY ROW_NUMBER() OVER (PARTITION BY {0} ORDER BY {0}) {test}",
            keys.join(", ")
        )
    };
    let (u, d) = if keys.is_empty() {
        (
            format!("SELECT {list} FROM {from}"),
            format!("SELECT {list} FROM {from}"),
        )
    } else {
        (rank("= 1"), rank("> 1"))
    };
    let uq = simple_stream(g, tool, "unique", u, &input, input.cols.clone());
    let dp = simple_stream(g, tool, "duplicate", d, &input, input.cols.clone());
    vec![("unique".into(), uq), ("duplicate".into(), dp)]
}

fn sort(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let order: Vec<String> = config(tool.node)
        .and_then(|c| child(c, "SortInfo"))
        .map(|s| {
            children(s, "Field")
                .map(|f| {
                    format!(
                        "{} {}",
                        g.id(attr(f, "field")),
                        if attr(f, "order").eq_ignore_ascii_case("descending") {
                            "DESC"
                        } else {
                            "ASC"
                        }
                    )
                })
                .collect()
        })
        .unwrap_or_default();
    if order.is_empty() {
        return Some(input);
    }
    let body = format!(
        "SELECT {} FROM {} ORDER BY {}",
        select_list(g, &input.cols),
        g.name(input.cte),
        order.join(", ")
    );
    Some(simple_stream(
        g,
        tool,
        "output",
        body,
        &input,
        input.cols.clone(),
    ))
}

fn sample(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let mode = child_text(cfg, "Mode").unwrap_or("First");
    let n = child_text(cfg, "N").and_then(|n| n.parse::<u64>().ok());
    let mut body = format!(
        "SELECT {} FROM {}",
        select_list(g, &input.cols),
        g.name(input.cte)
    );
    let grouped = cfg
        .descendants()
        .any(|d| d.has_tag_name("GroupFields") && d.children().any(|c| c.has_tag_name("Field")));
    if grouped {
        // A limit of the whole stream would be a different set of rows than one of each group.
        g.warn(format!(
            "tool {}: the Sample takes rows of each group, which is not read: it keeps every row",
            tool.id
        ));
    } else if mode.eq_ignore_ascii_case("first")
        && let Some(n) = n
    {
        body.push_str(&format!(" LIMIT {n}"));
    }
    Some(simple_stream(
        g,
        tool,
        "output",
        body,
        &input,
        input.cols.clone(),
    ))
}

fn record_id(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let name = config(tool.node)
        .and_then(|c| child_text(c, "FieldName"))
        .filter(|n| !n.is_empty())
        .unwrap_or("RecordID")
        .to_string();
    let mut cols = input.cols.clone();
    let list = select_list(g, &input.cols);
    if let Some(c) = cols.as_mut() {
        c.push(Col {
            name: name.clone(),
            ty: Some("Int64".into()),
        });
    }
    let body = format!(
        "SELECT {list}, ROW_NUMBER() OVER () AS {} FROM {}",
        g.id(&name),
        g.name(input.cte)
    );
    let mut stream = simple_stream(g, tool, "output", body, &input, cols);
    stream.marks.insert(name.to_lowercase());
    Some(stream)
}

fn append_fields(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let target = inputs.get("targets").and_then(|v| v.first()).cloned()?;
    let source = inputs.get("source").and_then(|v| v.first()).cloned()?;
    let cfg = config(tool.node)?;
    let (items, cols, marks) = sided_items(
        g,
        &select_fields(cfg),
        ["Targets_", "Source_"],
        ["t", "s"],
        [&target, &source],
    );
    let body = format!(
        "SELECT {} FROM {} AS t CROSS JOIN {} AS s",
        items.join(", "),
        g.name(target.cte),
        g.name(source.cte)
    );
    let cte = g.add(
        &format!("t{}_output", tool.id),
        body,
        vec![target.cte, source.cte],
    );
    Some(Stream { cte, cols, marks })
}

fn cross_tab(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let groups: Vec<String> = child(cfg, "GroupFields")
        .map(|g| {
            children(g, "Field")
                .map(|f| attr(f, "field").to_string())
                .collect()
        })
        .unwrap_or_default();
    let header = child(cfg, "HeaderField")
        .map(|h| attr(h, "field").to_string())
        .unwrap_or_default();
    let data = child(cfg, "DataField")
        .map(|h| attr(h, "field").to_string())
        .unwrap_or_default();
    let methods: Vec<String> = child(cfg, "Methods")
        .map(|m| {
            children(m, "Method")
                .map(|f| attr(f, "method").to_string())
                .collect()
        })
        .unwrap_or_default();
    let mut items: Vec<String> = groups.iter().map(|x| g.id(x)).collect();
    let mut cols: Vec<Col> = groups
        .iter()
        .map(|g| Col {
            name: g.clone(),
            ty: None,
        })
        .collect();
    let (h, d) = (g.id(&header), g.id(&data));
    let inner = format!("CASE WHEN {h} IS NOT NULL THEN {d} END");
    for method in if methods.is_empty() {
        vec!["Sum".to_string()]
    } else {
        methods
    } {
        let value = match method.to_ascii_lowercase().as_str() {
            "sum" => format!("SUM({inner})"),
            "avg" => format!("AVG({inner})"),
            "min" => format!("MIN({inner})"),
            "max" => format!("MAX({inner})"),
            "count" => format!("COUNT({inner})"),
            "countdistinct" => format!("COUNT(DISTINCT {inner})"),
            other => format!("ALTERYX_{}({inner})", other.to_ascii_uppercase()),
        };
        let name = if items.len() > groups.len() {
            format!("{data}_{method}")
        } else {
            data.clone()
        };
        items.push(format!("{value} AS {}", g.id(&name)));
        cols.push(Col { name, ty: None });
    }
    g.warn(format!(
        "tool {}: the Cross Tab's output columns are named by the values of `{header}`, which are not known statically, so one column stands for them",
        tool.id
    ));
    let mut body = format!("SELECT {} FROM {}", items.join(", "), g.name(input.cte));
    if !groups.is_empty() {
        body.push_str(&format!(
            " GROUP BY {}",
            groups
                .iter()
                .map(|x| g.id(x))
                .collect::<Vec<_>>()
                .join(", ")
        ));
    }
    Some(simple_stream(g, tool, "output", body, &input, Some(cols)))
}

fn transpose(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let keys: Vec<String> = child(cfg, "KeyFields")
        .map(|g| {
            children(g, "Field")
                .map(|f| attr(f, "field").to_string())
                .collect()
        })
        .unwrap_or_default();
    let mut data: Vec<String> = child(cfg, "DataFields")
        .map(|g| {
            children(g, "Field")
                .filter(|f| {
                    attr(*f, "selected").is_empty()
                        || attr(*f, "selected").eq_ignore_ascii_case("true")
                })
                .map(|f| attr(f, "field").to_string())
                .collect()
        })
        .unwrap_or_default();
    if data.is_empty()
        && let Some(cols) = &input.cols
    {
        data = cols
            .iter()
            .filter(|c| find_name(&keys, &c.name).is_none())
            .map(|c| c.name.clone())
            .collect();
    }
    if data.is_empty() {
        return Some(input);
    }
    let key_items: Vec<String> = keys.iter().map(|k| g.id(k)).collect();
    let from = g.name(input.cte).to_string();
    let branches: Vec<String> = data
        .iter()
        .map(|d| {
            let mut items = key_items.clone();
            items.push(format!("{} AS Name", sql::string(d)));
            items.push(format!("{} AS Value", g.id(d)));
            format!("SELECT {} FROM {from}", items.join(", "))
        })
        .collect();
    let mut cols: Vec<Col> = keys
        .iter()
        .map(|k| Col {
            name: k.clone(),
            ty: None,
        })
        .collect();
    cols.push(Col {
        name: "Name".into(),
        ty: None,
    });
    cols.push(Col {
        name: "Value".into(),
        ty: None,
    });
    Some(simple_stream(
        g,
        tool,
        "output",
        branches.join(" UNION ALL "),
        &input,
        Some(cols),
    ))
}

fn find_name<'a>(names: &'a [String], name: &str) -> Option<&'a String> {
    names.iter().find(|n| n.eq_ignore_ascii_case(name))
}

fn multi_row(g: &mut Gen, tool: &Tool, inputs: &Inputs) -> Option<Stream> {
    let input = first(inputs, "input")?.clone();
    let cfg = config(tool.node)?;
    let update =
        child(cfg, "UpdateField").is_some_and(|u| attr(u, "value").eq_ignore_ascii_case("true"));
    let name = if update {
        child_text(cfg, "UpdateField_Name")
    } else {
        child_text(cfg, "CreateField_Name")
    }
    .unwrap_or("")
    .to_string();
    let text = child_text(cfg, "Expression").unwrap_or("").to_string();
    let groups: Vec<String> = child(cfg, "GroupByFields")
        .map(|x| {
            children(x, "Field")
                .map(|f| g.id(attr(f, "field")))
                .collect()
        })
        .unwrap_or_default();
    if name.is_empty() {
        return Some(input);
    }
    let known: Vec<Col> = input.cols.clone().unwrap_or_default();
    let quote = g.quote;
    let partition = if groups.is_empty() {
        String::new()
    } else {
        format!("PARTITION BY {}", groups.join(", "))
    };
    let missing = std::cell::RefCell::new(Vec::<String>::new());
    let value = {
        let field = |n: &str| find(&known, n).map(|c| (sql::ident(n, quote), ty_of(c)));
        let row = |offset: i32, n: &str| {
            if input.cols.is_some() && find(&known, n).is_none() {
                missing.borrow_mut().push(n.to_string());
            }
            format!(
                "{}({}, {}) OVER ({partition})",
                if offset < 0 { "LAG" } else { "LEAD" },
                sql::ident(n, quote),
                offset.abs()
            )
        };
        let mut cx = Cx {
            quote,
            field: &field,
            row: &row,
            row_dependent: false,
        };
        translate(&text, &mut cx).map(|(s, _)| s)
    };
    // Another row's value of a field the tool does not receive (its own new field, as a running
    // total reads it) is not a column of its input, so the formula is not kept.
    let mut absent = missing.into_inner();
    absent.sort();
    absent.dedup();
    let value = match (value, absent) {
        (Ok(_), absent) if !absent.is_empty() => Err(format!(
            "it reads `{}` of another row, which is not a field it receives",
            absent.join("`, `")
        )),
        (other, _) => other,
    };
    let value = value.unwrap_or_else(|error| {
        g.warn(format!(
            "tool {}: the Multi-Row Formula for `{name}` is not read ({error}); it is opaque",
            tool.id
        ));
        let args: Vec<String> = bracketed(&text)
            .iter()
            .filter(|n| input.cols.is_none() || find(&known, n).is_some())
            .map(|n| sql::ident(n, quote))
            .collect::<BTreeSet<String>>()
            .into_iter()
            .collect();
        format!("ALTERYX_UNPARSED({})", args.join(", "))
    });
    let mut items = Vec::new();
    let mut cols = Vec::new();
    if input.cols.is_none() {
        items.push("*".to_string());
    }
    for c in &known {
        if c.name.eq_ignore_ascii_case(&name) {
            items.push(format!("{value} AS {}", g.id(&c.name)));
        } else {
            items.push(g.id(&c.name));
        }
        cols.push(c.clone());
    }
    if find(&known, &name).is_none() {
        items.push(format!("{value} AS {}", g.id(&name)));
        cols.push(Col {
            name: name.clone(),
            ty: None,
        });
    }
    let body = format!("SELECT {} FROM {}", items.join(", "), g.name(input.cte));
    let mut stream = simple_stream(
        g,
        tool,
        "output",
        body,
        &input,
        if input.cols.is_some() {
            Some(cols)
        } else {
            None
        },
    );
    stream.marks.insert(name.to_lowercase());
    Some(stream)
}

fn macro_input(g: &mut Gen, tool: &Tool) -> Option<Stream> {
    let name = config(tool.node)
        .and_then(|c| child_text(c, "Name"))
        .unwrap_or("Input")
        .to_ascii_lowercase();
    // A macro read on its own, with nothing connected, has no input.
    if g.macro_inputs.is_empty() {
        return None;
    }
    // By its name; else by its place among the macro's inputs when the caller connects as many as
    // there are; otherwise it is not connected, and no other stream stands in for it.
    if let Some((_, streams)) = g.macro_inputs.iter().find(|(n, _)| *n == name) {
        return streams.first().cloned();
    }
    let all: Vec<Node> = tool
        .node
        .document()
        .descendants()
        .filter(|n| {
            n.has_tag_name("Node")
                && n.children()
                    .find(|c| c.has_tag_name("GuiSettings"))
                    .and_then(|c| c.attribute("Plugin"))
                    .is_some_and(|p| plugin_key(p) == "macroinput.macroinput")
        })
        .collect();
    let place = all.iter().position(|n| *n == tool.node);
    if let Some(at) = place.filter(|_| all.len() == g.macro_inputs.len()) {
        return g.macro_inputs[at].1.first().cloned();
    }
    g.warn(format!(
        "tool {}: the macro input `{name}` is not connected to a stream of the same name, so it has none",
        tool.id
    ));
    None
}

fn macro_tool(
    g: &mut Gen,
    tool: &Tool,
    inputs: Inputs,
    wanted: &[String],
    path: &str,
    depth: usize,
) -> Vec<(String, Stream)> {
    let found = super::find_macro(g.macro_files, &g.here, path);
    let (key, text) = match found {
        super::Found::One(key) => {
            let text = g.macro_files.get(&key).cloned();
            (key, text)
        }
        super::Found::Missing => (file_name(path), None),
        super::Found::Ambiguous(keys) => {
            g.warn(format!(
                "macro `{}` (tool {}) is not expanded: more than one file has that name ({})",
                file_name(path),
                tool.id,
                keys.join(", ")
            ));
            return opaque(g, tool, &inputs, wanted);
        }
    };
    let file = key.clone();
    let file_exists = text.is_some();
    if !g.macros.contains(&file) {
        g.macros.push(file.clone());
    }
    let Some(text) = text.filter(|_| depth < MAX_MACRO_DEPTH && g.expanded < MAX_MACROS) else {
        let reason = if depth >= MAX_MACRO_DEPTH {
            "macros nest too deeply"
        } else if g.expanded >= MAX_MACROS && file_exists {
            "the workflow expands more macros than Konstruct reads"
        } else {
            "its file is not in the repository"
        };
        g.warn(format!(
            "macro `{file}` (tool {}) is not expanded: {reason}",
            tool.id
        ));
        return opaque(g, tool, &inputs, wanted);
    };
    g.expanded += 1;
    let saved_in = std::mem::take(&mut g.macro_inputs);
    let saved_out = std::mem::take(&mut g.macro_outputs);
    let saved_here = std::mem::replace(&mut g.here, super::folder_of(&key));
    let mut ordered: Vec<(String, Vec<Stream>)> = inputs.into_iter().collect();
    ordered.sort_by(|a, b| a.0.cmp(&b.0));
    g.macro_inputs = ordered;
    let result = g.expand(&text, &format!("{}m_", tool.id), depth);
    let outputs = std::mem::replace(&mut g.macro_outputs, saved_out);
    g.macro_inputs = saved_in;
    g.here = saved_here;
    if let Err(error) = result {
        g.warn(format!(
            "macro `{file}` (tool {}) is not read: {error}",
            tool.id
        ));
        return Vec::new();
    }
    // A macro's outputs are named by it; a connection that names none takes them in order.
    let mut out = Vec::new();
    for (i, (name, stream)) in outputs.iter().enumerate() {
        out.push((name.clone(), stream.clone()));
        if i == 0 {
            out.push(("output".to_string(), stream.clone()));
        }
    }
    out
}

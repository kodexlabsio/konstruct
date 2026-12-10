//! Names that are written as dynamic content, and the datasets that name tables and files.
//!
//! A dataset's table, a query, a path may be `@pipeline().parameters.table`, `@dataset().name` or
//! `@concat('raw/', item().folder)`. Nothing runs, so a name is known only when everything it is
//! made of is a literal: a parameter's default value, a dataset parameter the activity passes
//! as a literal, or an item of a ForEach whose list is a literal. Anything else is `Err` with
//! the reason, which the reader reports as a warning.

use std::rc::Rc;

use serde_json::{Map, Value};

use super::Factory;
use crate::plan::Table;

/// How deep an expression may nest before it is refused.
const MAX_DEPTH: usize = 32;
/// The longest string an expression may build.
const MAX_STRING: usize = 1 << 20;

/// What dynamic content can see: the pipeline's parameters and variables with their defaults,
/// the parameters of the dataset being read, and the item of the innermost ForEach.
#[derive(Clone, Debug, Default)]
pub struct Ctx {
    /// Shared, so that a context is copied for each item of a loop without copying its values.
    pub parameters: Rc<Map<String, Value>>,
    pub variables: Rc<Map<String, Value>>,
    pub dataset: Map<String, Value>,
    /// The parameters of the linked service a connection is read through.
    pub linked: Map<String, Value>,
    pub item: Option<Value>,
}

impl Ctx {
    /// The defaults of the `parameters` or `variables` object of a pipeline or a dataset.
    pub fn defaults(declared: Option<&Value>) -> Map<String, Value> {
        let mut out = Map::new();
        if let Some(Value::Object(map)) = declared {
            for (name, spec) in map {
                if let Some(default) = spec.get("defaultValue") {
                    out.insert(name.clone(), default.clone());
                }
            }
        }
        out
    }
}

/// A value as text, if it is a literal or dynamic content made of literals.
pub fn text(value: &Value, ctx: &Ctx) -> Result<String, String> {
    match value {
        Value::String(s) => interpolate(s, ctx),
        Value::Object(o) if o.get("type").and_then(Value::as_str) == Some("Expression") => {
            let expr = o
                .get("value")
                .and_then(Value::as_str)
                .ok_or("an expression with no value")?;
            let result = evaluate(expr.strip_prefix('@').unwrap_or(expr), ctx)?;
            stringify(&result)
        }
        Value::Number(n) => Ok(n.to_string()),
        Value::Bool(b) => Ok(b.to_string()),
        _ => Err("it is not a string".to_string()),
    }
}

/// A value, with dynamic content evaluated where it can be, for a parameter that is an object
/// or a list (a ForEach's items, a mapping).
pub fn value(value: &Value, ctx: &Ctx) -> Result<Value, String> {
    match value {
        Value::String(s) if s.starts_with('@') && !s.starts_with("@@") => evaluate(&s[1..], ctx),
        Value::Object(o) if o.get("type").and_then(Value::as_str) == Some("Expression") => {
            let expr = o
                .get("value")
                .and_then(Value::as_str)
                .ok_or("an expression with no value")?;
            evaluate(expr.strip_prefix('@').unwrap_or(expr), ctx)
        }
        other => Ok(other.clone()),
    }
}

fn interpolate(s: &str, ctx: &Ctx) -> Result<String, String> {
    if let Some(expr) = s.strip_prefix('@') {
        if expr.starts_with('@') {
            return Ok(expr.to_string());
        }
        return stringify(&evaluate(expr, ctx)?);
    }
    if !s.contains("@{") {
        return Ok(s.to_string());
    }
    let mut out = String::new();
    let mut rest = s;
    while let Some(start) = rest.find("@{") {
        out.push_str(&rest[..start]);
        let after = &rest[start + 2..];
        let end = closing_brace(after).ok_or("an unclosed @{")?;
        out.push_str(&stringify(&evaluate(&after[..end], ctx)?)?);
        rest = &after[end + 1..];
        if out.len() > MAX_STRING {
            return Err("it is too long".to_string());
        }
    }
    out.push_str(rest);
    Ok(out)
}

/// The position of the `}` that closes an interpolation, past strings that hold braces.
fn closing_brace(s: &str) -> Option<usize> {
    let mut quoted = false;
    for (i, c) in s.char_indices() {
        match c {
            '\'' => quoted = !quoted,
            '}' if !quoted => return Some(i),
            _ => {}
        }
    }
    None
}

fn stringify(v: &Value) -> Result<String, String> {
    match v {
        Value::String(s) => Ok(s.clone()),
        Value::Number(n) => Ok(n.to_string()),
        Value::Bool(b) => Ok(b.to_string()),
        Value::Null => Ok(String::new()),
        _ => Err("it is not a string".to_string()),
    }
}

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    Name(String),
    Str(String),
    Num(String),
    Open,
    Close,
    Comma,
    Dot,
    Left,
    Right,
}

fn lex(s: &str) -> Result<Vec<Tok>, String> {
    let chars: Vec<char> = s.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        match c {
            ' ' | '\t' | '\n' | '\r' => i += 1,
            '(' => {
                out.push(Tok::Open);
                i += 1;
            }
            ')' => {
                out.push(Tok::Close);
                i += 1;
            }
            ',' => {
                out.push(Tok::Comma);
                i += 1;
            }
            '.' => {
                out.push(Tok::Dot);
                i += 1;
            }
            '[' => {
                out.push(Tok::Left);
                i += 1;
            }
            ']' => {
                out.push(Tok::Right);
                i += 1;
            }
            '\'' => {
                let mut text = String::new();
                i += 1;
                loop {
                    match chars.get(i) {
                        None => return Err("an unclosed string".to_string()),
                        Some('\'') if chars.get(i + 1) == Some(&'\'') => {
                            text.push('\'');
                            i += 2;
                        }
                        Some('\'') => {
                            i += 1;
                            break;
                        }
                        Some(&c) => {
                            text.push(c);
                            i += 1;
                        }
                    }
                }
                out.push(Tok::Str(text));
            }
            c if c.is_ascii_digit() || c == '-' => {
                let start = i;
                i += 1;
                while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
                    i += 1;
                }
                out.push(Tok::Num(chars[start..i].iter().collect()));
            }
            c if c.is_alphabetic() || c == '_' => {
                let start = i;
                while i < chars.len() && (chars[i].is_alphanumeric() || chars[i] == '_') {
                    i += 1;
                }
                out.push(Tok::Name(chars[start..i].iter().collect()));
            }
            other => return Err(format!("`{other}` is not read")),
        }
    }
    Ok(out)
}

fn evaluate(expr: &str, ctx: &Ctx) -> Result<Value, String> {
    let tokens = lex(expr)?;
    let mut parser = Eval {
        tokens: &tokens,
        at: 0,
        ctx,
    };
    let result = parser.expression(0)?;
    if parser.at != tokens.len() {
        return Err("it is not read to its end".to_string());
    }
    Ok(result)
}

struct Eval<'a> {
    tokens: &'a [Tok],
    at: usize,
    ctx: &'a Ctx,
}

impl Eval<'_> {
    fn peek(&self) -> Option<&Tok> {
        self.tokens.get(self.at)
    }

    fn expression(&mut self, depth: usize) -> Result<Value, String> {
        if depth > MAX_DEPTH {
            return Err("it nests too deeply".to_string());
        }
        let mut value = match self.tokens.get(self.at).cloned() {
            Some(Tok::Str(s)) => {
                self.at += 1;
                Value::String(s)
            }
            Some(Tok::Num(n)) => {
                self.at += 1;
                n.parse::<i64>()
                    .map(Value::from)
                    .or_else(|_| n.parse::<f64>().map(Value::from))
                    .map_err(|_| format!("`{n}` is not a number"))?
            }
            Some(Tok::Name(name)) => {
                self.at += 1;
                if self.peek() == Some(&Tok::Open) {
                    self.at += 1;
                    let mut args = Vec::new();
                    if self.peek() != Some(&Tok::Close) {
                        loop {
                            args.push(self.expression(depth + 1)?);
                            match self.peek() {
                                Some(Tok::Comma) => self.at += 1,
                                _ => break,
                            }
                        }
                    }
                    if self.peek() != Some(&Tok::Close) {
                        return Err("an unclosed bracket".to_string());
                    }
                    self.at += 1;
                    match self.direct(&name, &args)? {
                        Some(v) => v,
                        None => self.call(&name, args)?,
                    }
                } else {
                    match name.as_str() {
                        "true" => Value::Bool(true),
                        "false" => Value::Bool(false),
                        "null" => Value::Null,
                        other => return Err(format!("`{other}` is not read")),
                    }
                }
            }
            _ => return Err("it is not read".to_string()),
        };
        loop {
            match self.peek() {
                Some(Tok::Dot) => {
                    self.at += 1;
                    let Some(Tok::Name(field)) = self.tokens.get(self.at).cloned() else {
                        return Err("a name is missing after a dot".to_string());
                    };
                    self.at += 1;
                    value = member(&value, &field)?;
                }
                Some(Tok::Left) => {
                    self.at += 1;
                    let index = self.expression(depth + 1)?;
                    if self.peek() != Some(&Tok::Right) {
                        return Err("an unclosed index".to_string());
                    }
                    self.at += 1;
                    value = match (&value, &index) {
                        (Value::Array(items), Value::Number(n)) => n
                            .as_u64()
                            .and_then(|i| items.get(i as usize))
                            .cloned()
                            .ok_or("an index is out of range")?,
                        (Value::Object(_), Value::String(key)) => member(&value, key)?,
                        _ => return Err("it cannot be indexed".to_string()),
                    };
                }
                _ => break,
            }
        }
        Ok(value)
    }

    /// `pipeline().parameters.x`, `dataset().x` and `linkedService().x` looked up by their name,
    /// without building the object they are members of.
    fn direct(&mut self, name: &str, args: &[Value]) -> Result<Option<Value>, String> {
        if !args.is_empty() {
            return Ok(None);
        }
        let name = name.to_ascii_lowercase();
        let names = |at: usize| -> Option<(String, usize)> {
            match (self.tokens.get(at), self.tokens.get(at + 1)) {
                (Some(Tok::Dot), Some(Tok::Name(n))) => Some((n.clone(), at + 2)),
                _ => None,
            }
        };
        let (map, key, end): (&Map<String, Value>, String, usize) = match name.as_str() {
            "pipeline" => match names(self.at) {
                Some((first, next)) if first == "parameters" => match names(next) {
                    Some((key, end)) => (&self.ctx.parameters, key, end),
                    None => return Ok(None),
                },
                _ => return Ok(None),
            },
            "dataset" | "linkedservice" => match names(self.at) {
                Some((key, end)) => (
                    if name == "dataset" {
                        &self.ctx.dataset
                    } else {
                        &self.ctx.linked
                    },
                    key,
                    end,
                ),
                None => return Ok(None),
            },
            _ => return Ok(None),
        };
        let value = map
            .get(&key)
            .or_else(|| {
                map.iter()
                    .find(|(k, _)| k.eq_ignore_ascii_case(&key))
                    .map(|(_, v)| v)
            })
            .cloned()
            .ok_or_else(|| format!("`{key}` has no default value"))?;
        self.at = end;
        Ok(Some(value))
    }

    fn call(&self, name: &str, args: Vec<Value>) -> Result<Value, String> {
        let strings = |args: &[Value]| -> Result<Vec<String>, String> {
            args.iter().map(stringify).collect()
        };
        match name.to_ascii_lowercase().as_str() {
            "pipeline" => {
                let mut object = Map::new();
                object.insert(
                    "parameters".to_string(),
                    Value::Object((*self.ctx.parameters).clone()),
                );
                Ok(Value::Object(object))
            }
            "dataset" => Ok(Value::Object(self.ctx.dataset.clone())),
            "linkedservice" => Ok(Value::Object(self.ctx.linked.clone())),
            "item" => self
                .ctx
                .item
                .clone()
                .ok_or_else(|| "`item()` is not a literal here".to_string()),
            "variables" | "parameters" => {
                let key = args
                    .first()
                    .and_then(Value::as_str)
                    .ok_or("a name is missing")?;
                let from = if name.eq_ignore_ascii_case("variables") {
                    &self.ctx.variables
                } else {
                    &self.ctx.parameters
                };
                from.get(key)
                    .cloned()
                    .ok_or_else(|| format!("`{key}` has no default value"))
            }
            "concat" => Ok(Value::String(strings(&args)?.concat())),
            "string" => Ok(Value::String(stringify(
                args.first().ok_or("an argument is missing")?,
            )?)),
            "tolower" => Ok(Value::String(strings(&args)?.concat().to_lowercase())),
            "toupper" => Ok(Value::String(strings(&args)?.concat().to_uppercase())),
            "trim" => Ok(Value::String(strings(&args)?.concat().trim().to_string())),
            "coalesce" => Ok(args
                .into_iter()
                .find(|v| !v.is_null())
                .unwrap_or(Value::Null)),
            "replace" => {
                let s = strings(&args)?;
                if s.len() != 3 {
                    return Err("replace takes three arguments".to_string());
                }
                Ok(Value::String(s[0].replace(&s[1], &s[2])))
            }
            "createarray" => Ok(Value::Array(args)),
            "json" => {
                let s = stringify(args.first().ok_or("an argument is missing")?)?;
                serde_json::from_str(&s).map_err(|_| "it is not JSON".to_string())
            }
            other => Err(format!("`{other}` is computed at run time")),
        }
    }
}

fn member(value: &Value, field: &str) -> Result<Value, String> {
    match value {
        Value::Object(map) => map
            .get(field)
            .or_else(|| {
                map.iter()
                    .find(|(k, _)| k.eq_ignore_ascii_case(field))
                    .map(|(_, v)| v)
            })
            .cloned()
            .ok_or_else(|| format!("`{field}` has no default value")),
        _ => Err(format!("`{field}` is not a member")),
    }
}

/// The dialect SQL against a store of this type is written in.
pub fn dialect(ty: &str) -> Option<&'static str> {
    let t = ty.to_ascii_lowercase();
    // The SQL API of Cosmos DB and its likes are not SQL of a database's.
    if [
        "cosmos",
        "mongo",
        "documentdb",
        "rest",
        "odata",
        "salesforce",
    ]
    .iter()
    .any(|w| t.contains(w))
    {
        return None;
    }
    let has = |words: &[&str]| words.iter().any(|w| t.contains(w));
    if has(&["snowflake"]) {
        Some("snowflake")
    } else if has(&["postgres"]) {
        Some("postgres")
    } else if has(&["mysql", "mariadb"]) {
        Some("mysql")
    } else if has(&["oracle"]) {
        Some("oracle")
    } else if has(&["databricks"]) {
        Some("databricks")
    } else if has(&["bigquery"]) {
        Some("bigquery")
    } else if has(&["redshift"]) {
        Some("redshift")
    } else if has(&["sql", "synapse", "lakehouse", "warehouse"]) {
        Some("tsql")
    } else {
        None
    }
}

/// The dialect of the query a source of this type runs, when its query is SQL a database
/// reads: a source type that is not known to be one has none (a Cosmos DB query, a SOQL query).
/// A source with no type is the project's own SQL, T-SQL.
pub fn query_dialect(ty: &str) -> Option<&'static str> {
    if ty.is_empty() {
        return Some("tsql");
    }
    let t = ty.to_ascii_lowercase();
    let name = t
        .strip_suffix("source")
        .or_else(|| t.strip_suffix("sink"))
        .unwrap_or(&t);
    Some(match name {
        "sql"
        | "sqlserver"
        | "azuresql"
        | "sqlmi"
        | "azuresqlmi"
        | "sqldw"
        | "azuresqldw"
        | "synapse"
        | "amazonrdsforsqlserver"
        | "sqlpool" => "tsql",
        "oracle" | "amazonrdsfororacle" => "oracle",
        "mysql" | "azuremysql" | "amazonrdsformysql" | "mariadb" => "mysql",
        "postgresql" | "azurepostgresql" | "postgresqlv2" | "amazonrdsforpostgresql" => "postgres",
        "snowflake" | "snowflakev2" => "snowflake",
        "amazonredshift" | "redshift" => "redshift",
        "googlebigquery" | "googlebigqueryv2" => "bigquery",
        "azuredatabricksdeltalake" | "databricksdeltalake" => "databricks",
        "teradata" => "teradata",
        _ => return None,
    })
}

fn strip_quotes(part: &str) -> String {
    let part = part.trim();
    let part = part
        .strip_prefix('[')
        .and_then(|p| p.strip_suffix(']'))
        .or_else(|| part.strip_prefix('"').and_then(|p| p.strip_suffix('"')))
        .or_else(|| part.strip_prefix('`').and_then(|p| p.strip_suffix('`')))
        .unwrap_or(part);
    part.to_string()
}

/// A text of a linked service that may be dynamic content over its own parameters: a plain text
/// is itself, and one that is dynamic is evaluated or is an error.
fn linked_text(value: &Value, ctx: &Ctx) -> Result<Option<String>, String> {
    let dynamic = match value {
        Value::String(s) => s.starts_with('@') || s.contains("@{"),
        Value::Object(o) => o.get("type").and_then(Value::as_str) == Some("Expression"),
        _ => false,
    };
    let plain = match value {
        Value::String(s) => Some(s.clone()),
        // A secret or a Key Vault reference has no text to read.
        Value::Object(o) => o.get("value").and_then(Value::as_str).map(str::to_string),
        _ => None,
    };
    if dynamic {
        text(value, ctx).map(Some)
    } else {
        Ok(plain)
    }
}

/// The context a linked service's own dynamic content sees: its parameters at their defaults,
/// then as the reference to it (a dataset's `linkedServiceName`) passes them.
fn linked_context(linked: Option<&Value>, reference: Option<&Value>, ctx: &Ctx) -> Ctx {
    let mut out = Ctx {
        linked: Ctx::defaults(linked.and_then(|l| l.get("parameters"))),
        ..ctx.clone()
    };
    if let Some(reference) = reference
        && let Some(Value::Object(given)) = reference.get("parameters")
    {
        for (name, v) in given {
            match value(v, ctx) {
                Ok(resolved) => {
                    out.linked.insert(name.clone(), resolved);
                }
                Err(_) => {
                    out.linked.remove(name);
                }
            }
        }
    }
    out
}

/// The database a linked service's connection string names, or why it cannot be known.
fn database_of(linked: Option<&Value>, ctx: &Ctx) -> Result<Option<String>, String> {
    let Some(props) = linked.and_then(|l| l.get("typeProperties")) else {
        return Ok(None);
    };
    let why = |what: &str, e: String| format!("the linked service's {what} is not a literal: {e}");
    if let Some(database) = props.get("database")
        && let Some(name) = linked_text(database, ctx).map_err(|e| why("database", e))?
    {
        return Ok(Some(name));
    }
    let Some(conn) = props.get("connectionString") else {
        return Ok(None);
    };
    let conn = linked_text(conn, ctx).map_err(|e| why("connection string", e))?;
    Ok(conn.and_then(|conn| {
        conn.split(';').find_map(|pair| {
            let (key, value) = pair.split_once('=')?;
            let key = key.trim().to_ascii_lowercase();
            (key == "initial catalog" || key == "database").then(|| value.trim().to_string())
        })
    }))
}

/// The account, host or workspace a linked service connects to.
fn account_of(linked: Option<&Value>, name: &str) -> String {
    let fallback = || name.to_string();
    let Some(props) = linked.and_then(|l| l.get("typeProperties")) else {
        return fallback();
    };
    for key in ["url", "serviceEndpoint", "accountName", "host", "server"] {
        if let Some(v) = props.get(key).and_then(Value::as_str) {
            let v = v
                .trim_start_matches("https://")
                .trim_start_matches("http://");
            return v.trim_end_matches('/').to_string();
        }
    }
    if let Some(conn) = props.get("connectionString").and_then(Value::as_str) {
        for pair in conn.split(';') {
            if let Some((k, v)) = pair.split_once('=')
                && k.trim().eq_ignore_ascii_case("AccountName")
            {
                return v.trim().to_string();
            }
        }
    }
    fallback()
}

/// The table or file a dataset (a definition, or the settings Fabric keeps inline) names, with
/// the dataset's own parameters in `ctx.dataset` and the reference it makes to its linked service
/// (`linkedServiceName`, with the parameters it passes it) in `linked_reference`.
pub fn table_of(
    factory: &Factory,
    dataset: &Value,
    linked_reference: Option<&Value>,
    ctx: &Ctx,
) -> Result<Table, String> {
    let ty = dataset.get("type").and_then(Value::as_str).unwrap_or("");
    let props = dataset.get("typeProperties").unwrap_or(&Value::Null);
    let linked_name = linked_reference
        .and_then(|r| r.get("referenceName"))
        .and_then(Value::as_str);
    let linked = linked_name
        .and_then(|n| factory.linked.get(n))
        .map(|r| &r.props);
    let linked_ctx = linked_context(linked, linked_reference, ctx);
    let columns: Vec<String> = dataset
        .get("schema")
        .or_else(|| dataset.get("structure"))
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|c| c.get("name").and_then(Value::as_str).map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    // A name that is there and empty is not a name: it is not dropped, or a table named
    // `[dbo].[]` would be `dbo`.
    let named = |key: &str| -> Result<Option<String>, String> {
        match props.get(key) {
            None | Some(Value::Null) => Ok(None),
            Some(v) => match text(v, ctx) {
                Ok(t) if t.trim().is_empty() => Err(format!("its {key} is empty")),
                Ok(t) => Ok(Some(t)),
                Err(why) => Err(format!("{key} is not a literal: {why}")),
            },
        }
    };
    let (schema, table, table_name) = (named("schema")?, named("table")?, named("tableName")?);
    let dialect = dialect(ty).or_else(|| linked_type(linked).and_then(dialect_of));
    if table.is_some() || table_name.is_some() {
        let mut parts: Vec<String> = Vec::new();
        let database = match named("database")? {
            Some(d) => Some(d),
            None => database_of(linked, &linked_ctx)?,
        };
        if let Some(database) = database {
            parts.push(database);
        }
        match (schema, table, table_name) {
            (schema, Some(table), _) => {
                parts.extend(schema.map(|s| strip_quotes(&s)));
                parts.push(strip_quotes(&table));
            }
            (_, None, Some(full)) => parts.extend(crate::plan::name_parts(&full)),
            _ => {}
        }
        if parts.is_empty() {
            return Err("its table is empty".to_string());
        }
        let mut table = Table::relation(parts, dialect);
        table.columns = columns;
        return Ok(table);
    }
    if let Some(location) = props.get("location") {
        let get = |key: &str| -> Result<Option<String>, String> {
            match location.get(key) {
                None | Some(Value::Null) => Ok(None),
                Some(v) => text(v, ctx)
                    .map(Some)
                    .map_err(|why| format!("{key} is not a literal: {why}")),
            }
        };
        let kind = location
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_ascii_lowercase();
        let system = if kind.contains("blobfs") || kind.contains("datalakestoregen2") {
            "adls_gen2"
        } else if kind.contains("datalakestore") {
            "adls_gen1"
        } else if kind.contains("blob") {
            "azure_blob"
        } else if kind.contains("s3") {
            "s3"
        } else if kind.contains("lakehouse") {
            "onelake"
        } else {
            "files"
        };
        let mut path: Vec<String> = Vec::new();
        for key in [
            "container",
            "fileSystem",
            "bucketName",
            "folderPath",
            "fileName",
        ] {
            if let Some(part) = get(key)? {
                path.extend(
                    part.split('/')
                        .filter(|p| !p.is_empty())
                        .map(str::to_string),
                );
            }
        }
        if path.is_empty() {
            return Err("its location names no path".to_string());
        }
        let account = account_of(linked, linked_name.unwrap_or("storage"));
        let mut file = Table::file(vec![system.to_string(), account, path.join("/")]);
        file.columns = columns;
        file.positional = ty.eq_ignore_ascii_case("DelimitedText")
            && props.get("firstRowAsHeader").and_then(Value::as_bool) != Some(true);
        return Ok(file);
    }
    Err(format!(
        "a dataset of type {} that names no table or file location",
        if ty.is_empty() { "?" } else { ty }
    ))
}

fn linked_type(linked: Option<&Value>) -> Option<&str> {
    linked?.get("type")?.as_str()
}

fn dialect_of(ty: &str) -> Option<&'static str> {
    dialect(ty)
}

/// A reference's parameters, evaluated in the context of the activity that passes them.
pub fn reference_parameters(reference: &Value, outer: &Ctx) -> (Map<String, Value>, Vec<String>) {
    let mut out = Map::new();
    let mut problems = Vec::new();
    if let Some(Value::Object(given)) = reference.get("parameters") {
        for (name, v) in given {
            match value(v, outer) {
                Ok(resolved) => {
                    out.insert(name.clone(), resolved);
                }
                Err(why) => problems.push(format!("parameter {name} is not a literal: {why}")),
            }
        }
    }
    (out, problems)
}

/// The table or file of a dataset reference (`{"referenceName": ...}`), or why it is not known.
pub fn dataset_table(factory: &Factory, reference: &Value, outer: &Ctx) -> Result<Table, String> {
    let name = reference
        .get("referenceName")
        .and_then(Value::as_str)
        .ok_or("a dataset reference has no name")?;
    let Some(resource) = factory.datasets.get(name) else {
        return Err(format!("dataset {name} is not in the repository"));
    };
    let (given, problems) = reference_parameters(reference, outer);
    let mut inner = Ctx {
        dataset: Ctx::defaults(resource.props.get("parameters")),
        ..outer.clone()
    };
    for (k, v) in given {
        inner.dataset.insert(k, v);
    }
    let linked = resource.props.get("linkedServiceName");
    table_of(factory, &resource.props, linked, &inner).map_err(|why| {
        let extra = if problems.is_empty() {
            String::new()
        } else {
            format!(" ({})", problems.join("; "))
        };
        format!("dataset {name}: {why}{extra}")
    })
}

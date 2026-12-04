//! dbt's side of the renderer: `ref`, `source`, `var`, `config` and the rest of what a model sees,
//! as inert stand-ins (nothing here reads a file, runs a query or reaches the environment), the
//! macros of the project and of its installed packages, and `adapter.dispatch`.

use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

use super::blocks::blocks;
use super::builtins;
use super::eval::{Budget, Callable, Error, Function, Host, Interp, Kwargs, Scope};
use super::parse::parse;
use super::value::{Object, Value};

/// The relations a manifest names.
#[derive(Default)]
pub struct Tables {
    /// A model's name, then the relation of the first model, seed or snapshot of that name.
    pub relations: HashMap<String, String>,
    /// A package and a name, then the relation.
    pub by_package: HashMap<(String, String), String>,
    /// A source's name and a table's, then the relation.
    pub sources: HashMap<(String, String), String>,
}

/// A macro file: where it is, as the caller names it, and its text.
#[derive(Clone, Default)]
pub struct MacroFile {
    pub path: String,
    pub text: String,
}

/// The macro files of a package or of the project, in the order they are read.
#[derive(Clone, Default)]
pub struct MacroFiles(pub Vec<MacroFile>);

impl From<&str> for MacroFiles {
    /// One file of `text`, with no path: for a caller that has the text alone.
    fn from(text: &str) -> Self {
        MacroFiles(vec![MacroFile {
            path: String::new(),
            text: text.to_string(),
        }])
    }
}

/// A macro file whose `{% macro %}` tags name macros it did not define, because their blocks do
/// not parse: the file, and those macros' names.
#[derive(Clone, Debug, PartialEq)]
pub struct Unparsed {
    pub path: String,
    pub macros: Vec<String>,
}

/// How many templates call a macro of each file in [`Unparsed`]: what a warning about the file
/// counts, read from each template's text alone, as a call in a comment counts too.
pub struct Callers {
    /// Each macro name that did not parse, and the files (indexes into the unparsed files) that
    /// declare it.
    owners: HashMap<String, Vec<usize>>,
    counts: Vec<usize>,
}

impl Callers {
    pub fn new(unparsed: &[Unparsed]) -> Callers {
        let mut owners: HashMap<String, Vec<usize>> = HashMap::new();
        for (at, file) in unparsed.iter().enumerate() {
            for name in &file.macros {
                owners.entry(name.clone()).or_default().push(at);
            }
        }
        Callers {
            owners,
            counts: vec![0; unparsed.len()],
        }
    }

    /// Counts `template` once for each file it calls a macro of. Each name is looked up once,
    /// however often the template calls it, so a template costs its length plus the files its
    /// names lead to, and never their product.
    pub fn add(&mut self, template: &str) {
        if self.owners.is_empty() {
            return;
        }
        let names: HashSet<&str> = called_names(template).collect();
        let files: HashSet<usize> = names
            .into_iter()
            .filter_map(|name| self.owners.get(name))
            .flatten()
            .copied()
            .collect();
        for at in files {
            self.counts[at] += 1;
        }
    }

    /// The count of each unparsed file, in their order.
    pub fn counts(&self) -> &[usize] {
        &self.counts
    }
}

/// The names `template` calls, by their plain names or a namespace (`name(`, `shop.name (`), as a
/// model calls a macro, in one pass; read from the text alone, so a call in a comment counts.
fn called_names(template: &str) -> impl Iterator<Item = &str> {
    let bytes = template.as_bytes();
    let word = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    let mut at = 0;
    std::iter::from_fn(move || {
        while at < bytes.len() {
            if !word(bytes[at]) {
                at += 1;
                continue;
            }
            let start = at;
            while at < bytes.len() && word(bytes[at]) {
                at += 1;
            }
            if bytes[start].is_ascii_digit() {
                continue; // a number, or a word that starts with a digit, names no macro
            }
            let mut next = at;
            while next < bytes.len() && bytes[next].is_ascii_whitespace() {
                next += 1;
            }
            if bytes.get(next) == Some(&b'(') {
                return Some(&template[start..at]);
            }
        }
        None
    })
}

/// The macro files of each package, and the project's own.
pub struct Macros {
    /// The packages' names and their macro files, in the order they are read.
    pub packages: Vec<(String, MacroFiles)>,
    pub own: MacroFiles,
    pub project_name: Option<String>,
    /// What `var()` gives: the project's `vars`, by name.
    pub variables: Vec<(String, Value)>,
    /// What `target.name` gives: the target Konstruct reads the models as (`prod` unless the
    /// configuration, `DBT_TARGET` or the profile names another).
    pub target_name: String,
    /// What `target.schema` and `target.database` give, as the profile's output for the target
    /// says; `None` where no profile gives it, when it renders as nothing and is a guess.
    pub target_schema: Option<String>,
    pub target_database: Option<String>,
    /// The packages `adapter.dispatch` searches for a macro namespace, in order, as
    /// `dispatch` in dbt_project.yml lists them (`search_order`).
    pub dispatch: Vec<(String, Vec<String>)>,
}

pub struct Renderer {
    host: Rc<Host>,
    /// What macros of the project and its packages were loaded with; kept so that the scopes
    /// their macros point to (weakly) live as long as the renderer.
    #[allow(dead_code)]
    base: Rc<Host>,
    #[allow(dead_code)]
    modules: Vec<Rc<Scope>>,
    budget: Rc<Budget>,
    /// The packages not used because their names are names of dbt's context or the project's.
    clashes: Vec<String>,
    /// The macro files with macros that did not parse.
    unparsed: Vec<Unparsed>,
    /// The project's overrides of `ref` and `source`, each with how many of its calls could not be
    /// followed and resolved as dbt's own instead.
    overrides: Vec<(String, Missed)>,
}

fn type_error(message: impl Into<String>) -> Error {
    Error::new(message)
}

/// The arguments of a call by position or name, for a stand-in that has a fixed signature.
fn bind<'a>(
    function: &str,
    params: &[&str],
    required: usize,
    args: &'a [Value],
    kwargs: &'a Kwargs,
) -> Result<Vec<Option<&'a Value>>, Error> {
    if args.len() > params.len() {
        return Err(type_error(format!(
            "{function}() takes at most {} arguments",
            params.len()
        )));
    }
    let mut bound: Vec<Option<&Value>> = params
        .iter()
        .enumerate()
        .map(|(at, _)| args.get(at))
        .collect();
    for (name, value) in kwargs {
        let at = params
            .iter()
            .position(|param| param == name)
            .ok_or_else(|| {
                type_error(format!(
                    "{function}() got an unexpected keyword argument '{name}'"
                ))
            })?;
        if bound[at].is_some() {
            return Err(type_error(format!(
                "{function}() got multiple values for '{name}'"
            )));
        }
        bound[at] = Some(value);
    }
    if bound.iter().take(required).any(Option::is_none) {
        return Err(type_error(format!(
            "{function}() is missing a required argument"
        )));
    }
    Ok(bound)
}

fn native(
    name: &str,
    call: impl Fn(&mut dyn Callable, &[Value], &Kwargs) -> Result<Value, Error> + 'static,
) -> Value {
    Function::native(name, Rc::new(call))
}

/// What a model that asks for `config` gets: a call that renders nothing, and attributes that are
/// not defined.
struct Config;

impl Object for Config {
    fn type_name(&self) -> &'static str {
        "function"
    }

    fn attr(&self, _: &str) -> Option<Value> {
        None
    }

    fn call(&self, _: &mut dyn Callable, _: &[Value], _: &Kwargs) -> Option<Result<Value, Error>> {
        Some(Ok(Value::from("")))
    }
}

/// `target`: what a model reads of the profile's target, which no model may change, so that one
/// model's `target.update(...)` is not another's. Its name is the one Konstruct is given: by
/// default `prod`, as the numbers the business reads are built by production, so a model is read
/// as a production target builds it, not as a developer's `dev` target samples it. Its schema and
/// database are the profile's where one gives them; otherwise what they render as is a guess.
struct Target {
    kind: String,
    name: String,
    schema: Option<String>,
    database: Option<String>,
}

impl Target {
    fn entries(&self) -> [(&'static str, Value); 4] {
        [
            ("type", Value::from(self.kind.as_str())),
            ("name", Value::from(self.name.as_str())),
            ("schema", Value::from(self.schema.as_deref().unwrap_or(""))),
            (
                "database",
                Value::from(self.database.as_deref().unwrap_or("")),
            ),
        ]
    }
}

/// The adapter's type when neither a manifest nor the caller names it: dispatch then finds the
/// `default__` macros, and what a template asks of the type is a guess.
pub(crate) const UNKNOWN_ADAPTER: &str = "default";

impl Object for Target {
    fn type_name(&self) -> &'static str {
        "dict"
    }

    fn unknown(&self, name: &str) -> bool {
        match name {
            "type" => self.kind == UNKNOWN_ADAPTER,
            "schema" => self.schema.is_none(),
            "database" => self.database.is_none(),
            _ => false,
        }
    }

    fn attr(&self, name: &str) -> Option<Value> {
        self.entries()
            .into_iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| value)
    }

    fn items(&self) -> Option<Vec<Value>> {
        Some(
            self.entries()
                .into_iter()
                .map(|(key, _)| Value::from(key))
                .collect(),
        )
    }

    fn method(
        &self,
        _: &mut dyn Callable,
        name: &str,
        args: &[Value],
        kwargs: &Kwargs,
    ) -> Option<Result<Value, Error>> {
        Some(match name {
            "get" => bind("get", &["key", "default"], 1, args, kwargs).map(|bound| {
                let found = bound[0]
                    .and_then(Value::as_str)
                    .and_then(|key| self.attr(key));
                found.or_else(|| bound[1].cloned()).unwrap_or(Value::None)
            }),
            "keys" => Ok(Value::list(self.items().unwrap_or_default())),
            "values" => Ok(Value::list(
                self.entries().into_iter().map(|(_, v)| v).collect(),
            )),
            "items" => Ok(Value::list(
                self.entries()
                    .into_iter()
                    .map(|(k, v)| Value::tuple(vec![Value::from(k), v]))
                    .collect(),
            )),
            "copy" => Ok(Value::dict(
                self.entries()
                    .into_iter()
                    .map(|(k, v)| (Value::from(k), v))
                    .collect(),
            )),
            _ => return None,
        })
    }

    fn text(&self) -> String {
        let inner: Vec<String> = self
            .entries()
            .iter()
            .map(|(k, v)| format!("'{k}': {}", v.repr()))
            .collect();
        format!("{{{}}}", inner.join(", "))
    }
}

/// A package's macros, as `dbt_utils.star(...)`.
struct Package(HashMap<String, Value>);

impl Object for Package {
    fn type_name(&self) -> &'static str {
        "_Namespace"
    }

    fn attr(&self, name: &str) -> Option<Value> {
        self.0.get(name).cloned()
    }
}

/// `builtins`: dbt's own `ref`, `source` and `config`, which a project's override of one of them
/// calls (`{% do return(builtins.source(a, b)) %}`) to resolve as dbt does.
struct Builtins(HashMap<String, Value>);

impl Object for Builtins {
    fn type_name(&self) -> &'static str {
        "dict"
    }

    fn attr(&self, name: &str) -> Option<Value> {
        self.0.get(name).cloned()
    }
}

struct Adapter {
    kind: String,
    /// The forms of dbt's own macros the adapter is given.
    family: Family,
    /// The project's own macros by name, which a dispatch without a namespace searches.
    macros: Rc<RefCell<HashMap<String, Value>>>,
    /// Each package's macros, the project's own under its name.
    packages: Rc<RefCell<HashMap<String, HashMap<String, Value>>>>,
    project: Option<String>,
    /// The search order of each macro namespace dbt_project.yml gives one.
    search: HashMap<String, Vec<String>>,
}

impl Adapter {
    /// The prefixes dbt tries a dispatched name with: the adapter's own, those of the adapters
    /// it is built on, then `default`.
    fn prefixes(&self) -> Vec<&str> {
        let parent = match self.kind.as_str() {
            "databricks" => Some("spark"),
            "redshift" => Some("postgres"),
            _ => None,
        };
        let mut found = vec![self.kind.as_str()];
        found.extend(parent);
        if self.kind != "default" {
            found.push("default");
        }
        found
    }

    /// The macro `adapter.dispatch(name, namespace)` gives, as dbt finds it: in each package of
    /// the namespace's search order (dbt_project.yml's `dispatch`, else the project then the
    /// namespace's own package, dbt's included, else the project alone), the adapter's prefixes
    /// in turn. dbt has each of its own macros for every adapter, so a search for one of them ends
    /// at dbt, with the form the adapter's family writes, and dbt is searched last where the
    /// search order leaves it out. What none of those has is looked for by its plain name too, in
    /// the same packages, which dbt does not do, so that a macro written for an adapter this
    /// renderer cannot know still renders.
    fn dispatch(&self, name: &str, namespace: Option<&str>) -> Value {
        let packages = self.packages.borrow();
        let macros = self.macros.borrow();
        let mut order: Vec<Option<&str>> = match namespace {
            Some(namespace) => match self.search.get(namespace) {
                Some(order) => order.iter().map(|p| Some(p.as_str())).collect(),
                None if packages.contains_key(namespace) || namespace == DBT => {
                    vec![self.project.as_deref(), Some(namespace)]
                }
                None => vec![None],
            },
            None => vec![None],
        };
        let own = DBT_MACROS
            .iter()
            .find(|(known, ..)| *known == name)
            .filter(|_| namespace == Some(DBT))
            .map(|&(known, ..)| known);
        if own.is_some() && !order.contains(&Some(DBT)) {
            order.push(Some(DBT));
        }
        let prefixes = self.prefixes();
        let find = |package: Option<&str>, candidate: &str| match package {
            Some(package) => packages
                .get(package)
                .and_then(|found| found.get(candidate))
                .cloned(),
            None => macros.get(candidate).cloned(),
        };
        order
            .iter()
            .find_map(|package| match (*package, own) {
                (Some(DBT), Some(own)) => Some(dbt_own(self.family, own)),
                _ => prefixes
                    .iter()
                    .find_map(|prefix| find(*package, &format!("{prefix}__{name}"))),
            })
            .or_else(|| order.iter().find_map(|package| find(*package, name)))
            .or_else(|| {
                prefixes
                    .iter()
                    .map(|prefix| format!("{prefix}__{name}"))
                    .chain([name.to_string()])
                    .find_map(|candidate| macros.get(&candidate).cloned())
            })
            .unwrap_or(Value::Undefined)
    }
}

impl Object for Adapter {
    fn type_name(&self) -> &'static str {
        "_Adapter"
    }

    fn attr(&self, name: &str) -> Option<Value> {
        (name == "type_").then(|| Value::from(self.kind.as_str()))
    }

    fn unknown(&self, name: &str) -> bool {
        name == "type_" && self.kind == UNKNOWN_ADAPTER
    }

    fn method(
        &self,
        call: &mut dyn Callable,
        name: &str,
        args: &[Value],
        kwargs: &Kwargs,
    ) -> Option<Result<Value, Error>> {
        Some(match name {
            "type" => bind("type", &[], 0, args, kwargs).map(|_| {
                if self.kind == UNKNOWN_ADAPTER {
                    call.guess();
                }
                Value::from(self.kind.as_str())
            }),
            "quote" => bind("quote", &["identifier"], 1, args, kwargs).map(|bound| {
                Value::from(format!(
                    "\"{}\"",
                    bound[0].map(Value::text).unwrap_or_default()
                ))
            }),
            "get_columns_in_relation" => {
                // No warehouse answers here: the call is noted, then left to stand in for what is
                // not known, as any other unknown call is.
                let relation = args.first().or_else(|| {
                    kwargs
                        .iter()
                        .find(|(key, _)| key == "relation")
                        .map(|(_, value)| value)
                });
                call.ask_columns(relation.map(Value::text).unwrap_or_default());
                return None;
            }
            "dispatch" => {
                bind("dispatch", &["name", "macro_namespace"], 1, args, kwargs).map(|bound| {
                    let name = bound[0].map(Value::text).unwrap_or_default();
                    let namespace = bound[1].and_then(Value::as_str);
                    self.dispatch(&name, namespace)
                })
            }
            _ => return None,
        })
    }
}

/// The adapters whose forms of dbt's cross-database macros differ from the plain SQL every
/// other adapter, and an adapter this renderer cannot know, is given.
#[derive(Clone, Copy, PartialEq)]
enum Family {
    /// DuckDB and ClickHouse: the portable SQL the renderer always wrote, whose `date_diff` their
    /// dialects read with both dates, as dbt-clickhouse's `dateDiff` is written.
    Plain,
    /// An adapter no one named and any other Konstruct writes no forms of its own for (MySQL,
    /// Oracle, SQLite, Glue): the portable SQL, except for `datediff`, which no portable form
    /// writes so that every dialect reads both dates.
    Other,
    /// Trino, whose `date_add` takes the part first, as a string.
    Trino,
    /// Athena, which writes dates as Trino does and names its types otherwise.
    Athena,
    /// Teradata, whose `replace` is `oreplace`.
    Teradata,
    Postgres,
    Redshift,
    Snowflake,
    BigQuery,
    /// Spark and Databricks.
    Spark,
    /// SQL Server, Fabric and Synapse, which keep dbt-adapters' `datediff` and are otherwise
    /// written in the portable form.
    SqlServer,
}

impl Family {
    fn of(adapter: &str) -> Family {
        match adapter {
            "postgres" => Family::Postgres,
            "redshift" => Family::Redshift,
            "snowflake" => Family::Snowflake,
            "bigquery" => Family::BigQuery,
            "spark" | "databricks" => Family::Spark,
            "trino" => Family::Trino,
            "athena" => Family::Athena,
            "teradata" => Family::Teradata,
            "sqlserver" | "fabric" | "synapse" => Family::SqlServer,
            "duckdb" | "clickhouse" => Family::Plain,
            _ => Family::Other,
        }
    }

    /// `api.Column.translate_type(name)`: dbt-adapters' `Column.TYPE_LABELS`, which names only
    /// `STRING`, or the adapter's own, and the name itself for a type it has no label for. Plain
    /// and Other keep the names the renderer always gave.
    fn translate_type(self, name: &str) -> String {
        let labels: &[(&str, &str)] = match self {
            Family::Plain | Family::Other | Family::SqlServer => &[
                ("STRING", "varchar"),
                ("TIMESTAMP", "timestamp"),
                ("FLOAT", "float"),
                ("INTEGER", "integer"),
                ("BOOLEAN", "boolean"),
            ],
            Family::Postgres | Family::Redshift | Family::Snowflake | Family::Teradata => {
                &[("STRING", "TEXT")]
            }
            Family::Trino => &[("STRING", "VARCHAR"), ("FLOAT", "DOUBLE")],
            Family::Athena => &[("STRING", "VARCHAR"), ("TEXT", "VARCHAR")],
            // dbt-bigquery's TYPE_LABELS, which name no other type.
            Family::BigQuery => &[
                ("TEXT", "STRING"),
                ("FLOAT", "FLOAT64"),
                ("INTEGER", "INT64"),
            ],
            Family::Spark => &[
                ("STRING", "STRING"),
                ("TIMESTAMP", "TIMESTAMP"),
                ("FLOAT", "FLOAT"),
                ("INTEGER", "INT"),
                ("BOOLEAN", "BOOLEAN"),
            ],
        };
        let upper = name.to_uppercase();
        labels
            .iter()
            .find(|(key, _)| *key == upper)
            .map_or_else(|| name.to_string(), |(_, label)| (*label).to_string())
    }

    /// `api.Column.numeric_type(name, precision, scale)`.
    ///
    /// Without both precision and scale dbt gives the bare type, and BigQuery never writes them.
    fn numeric_type(self, name: &str, precision: Option<&str>, scale: Option<&str>) -> String {
        let (Some(precision), Some(scale)) = (precision, scale) else {
            return match self {
                Family::Spark => "decimal".to_string(),
                _ => name.to_string(),
            };
        };
        match self {
            Family::BigQuery => name.to_string(),
            Family::Spark => format!("decimal({precision},{scale})"),
            _ => format!("{name}({precision},{scale})"),
        }
    }

    /// `dbt.type_string()` and the other type macros, or `None` for a name that is not one: the
    /// adapter's own macro where it has one, else dbt's, which asks `api.Column`.
    fn data_type(self, name: &str) -> Option<String> {
        let own = match (self, name) {
            (Family::Trino, "type_string") => Some("varchar"),
            (Family::Trino, "type_float") => Some("double"),
            (Family::Trino, "type_int") => Some("integer"),
            (Family::Trino, "type_numeric") => Some("decimal(28, 6)"),
            (Family::Athena, "type_string") => Some("VARCHAR"),
            (Family::Athena, "type_float") => Some("DOUBLE"),
            (Family::Athena, "type_int") => Some("INTEGER"),
            (Family::Athena, "type_numeric") => Some("DECIMAL(38,6)"),
            // dbt-teradata's is `LONG VARCHAR`, which sqlglot's Teradata reader does not parse.
            (Family::Teradata, "type_string") => Some("varchar"),
            (
                Family::Plain | Family::Other | Family::SqlServer | Family::BigQuery,
                "type_numeric",
            ) => Some("numeric"),
            _ => None,
        };
        if let Some(own) = own {
            return Some(own.to_string());
        }
        Some(match name {
            "type_string" => self.translate_type("string"),
            "type_timestamp" => self.translate_type("timestamp"),
            "type_float" => self.translate_type("float"),
            "type_int" => self.translate_type("integer"),
            "type_boolean" => self.translate_type("boolean"),
            "type_bigint" => "bigint".to_string(),
            "type_numeric" => self.numeric_type("numeric", Some("28"), Some("6")),
            _ => return None,
        })
    }

    /// `api.Column.string_type(size)`: dbt-adapters' `character varying(size)`, which Trino and
    /// Athena write as their `varchar`.
    fn string_type(self, size: &str) -> String {
        match self {
            Family::Trino => format!("varchar({size})"),
            Family::Athena if size.parse::<i64>().is_ok_and(|size| size <= 0) => {
                "varchar".to_string()
            }
            Family::Athena => format!("varchar({size})"),
            _ => format!("character varying({size})"),
        }
    }

    /// `dbt.date_trunc(datepart, date)`.
    fn date_trunc(self, datepart: &str, date: &str) -> String {
        match self {
            Family::BigQuery => format!("timestamp_trunc(cast({date} as timestamp), {datepart})"),
            Family::Teradata => format!("trunc(cast({date} AS DATE), '{datepart}')"),
            _ => format!("date_trunc('{datepart}', {date})"),
        }
    }

    /// `dbt.dateadd(datepart, interval, from_date_or_timestamp)`.
    fn dateadd(self, datepart: &str, interval: &str, from: &str) -> String {
        match self {
            Family::Plain | Family::Other | Family::SqlServer | Family::Teradata => {
                format!("date_add({from}, interval ({interval}) {datepart})")
            }
            Family::Trino | Family::Athena => format!("date_add('{datepart}', {interval}, {from})"),
            Family::Postgres => format!("{from} + ((interval '1 {datepart}') * ({interval}))"),
            Family::Redshift | Family::Snowflake => {
                format!("dateadd({datepart}, {interval}, {from})")
            }
            Family::BigQuery => {
                format!("datetime_add(cast({from} as datetime), interval {interval} {datepart})")
            }
            Family::Spark => match datepart {
                "day" | "week" => {
                    let times = if datepart == "week" { 7 } else { 1 };
                    format!("date_add({from}, cast({interval} * {times} as int))")
                }
                "month" | "quarter" | "year" => {
                    let times = match datepart {
                        "quarter" => 3,
                        "year" => 12,
                        _ => 1,
                    };
                    format!("add_months({from}, cast({interval} * {times} as int))")
                }
                _ => format!("{from} + interval {interval} {datepart}"),
            },
        }
    }

    /// `dbt.datediff(first_date, second_date, datepart)`, written so that the dialect the adapter
    /// is read in takes both dates as dates, or `None` for a part that names no date part (one
    /// only dbt renders, as a var set to an `env_var`) or that the adapter's macro refuses, and
    /// for an adapter Konstruct writes no forms for: DuckDB's `date_diff('day', a, b)` is read
    /// with `b` as a unit word in MySQL's, Oracle's and SQLite's dialects and sqlglot's default.
    fn datediff(self, first: &str, second: &str, datepart: &str) -> Option<String> {
        if !builtins::is_datepart(datepart) {
            return None;
        }
        Some(match self {
            Family::Other => return None,
            Family::Plain | Family::Spark => format!("date_diff('{datepart}', {first}, {second})"),
            // dbt-adapters' default, which Snowflake, SQL Server, Fabric and Synapse keep and
            // Redshift writes again.
            Family::Redshift | Family::Snowflake | Family::SqlServer => {
                format!("datediff({datepart}, {first}, {second})")
            }
            Family::BigQuery => format!(
                "datetime_diff(cast({second} as datetime), cast({first} as datetime), {datepart})"
            ),
            Family::Postgres => postgres_datediff(first, second, datepart)?,
            Family::Trino | Family::Athena => trino_datediff(first, second, datepart)?,
            // dbt-teradata writes `(second - first) <part>(4)`, which sqlglot's Teradata reader
            // does not parse; the cast to an interval of the part reads both dates.
            Family::Teradata => {
                let date = |text: &str| {
                    if text.starts_with('\'') {
                        format!("cast({text} as date)")
                    } else {
                        text.to_string()
                    }
                };
                format!(
                    "cast(({} - {}) as interval {datepart})",
                    date(second),
                    date(first)
                )
            }
        })
    }
}

/// dbt-postgres's `datediff`, which counts the boundaries of the part crossed between two dates.
fn postgres_datediff(first: &str, second: &str, datepart: &str) -> Option<String> {
    let parts = |part: &str, kind: &str| {
        format!("date_part('{part}', ({second})::{kind}) - date_part('{part}', ({first})::{kind})")
    };
    let floored = |part: &str| {
        format!(
            "floor(date_part('{part}', ({second})::timestamp)) - floor(date_part('{part}', ({first})::timestamp))"
        )
    };
    let within = |part: &str| postgres_datediff(first, second, part);
    Some(match datepart {
        "year" => format!("({})", parts("year", "date")),
        "quarter" => format!("({} * 4 + {})", within("year")?, parts("quarter", "date")),
        "month" => format!("({} * 12 + {})", within("year")?, parts("month", "date")),
        "day" => format!("(({second})::date - ({first})::date)"),
        "week" => format!(
            "({} / 7 + case when date_part('dow', ({first})::timestamp) <= date_part('dow', ({second})::timestamp) then case when {first} <= {second} then 0 else -1 end else case when {first} <= {second} then 1 else 0 end end)",
            within("day")?
        ),
        "hour" => format!("({} * 24 + {})", within("day")?, parts("hour", "timestamp")),
        "minute" => format!(
            "({} * 60 + {})",
            within("hour")?,
            parts("minute", "timestamp")
        ),
        "second" => format!("({} * 60 + {})", within("minute")?, floored("second")),
        "millisecond" => format!(
            "({} * 60000 + {})",
            within("minute")?,
            floored("millisecond")
        ),
        "microsecond" => format!(
            "({} * 60000000 + {})",
            within("minute")?,
            floored("microsecond")
        ),
        _ => return None,
    })
}

/// dbt-trino's `datediff`, which dbt-athena repeats.
fn trino_datediff(first: &str, second: &str, datepart: &str) -> Option<String> {
    let parts = |function: &str| {
        format!("{function}(CAST({second} AS TIMESTAMP)) - {function}(CAST({first} AS TIMESTAMP))")
    };
    let within = |part: &str| trino_datediff(first, second, part);
    Some(match datepart {
        "year" => format!("({})", parts("year")),
        "quarter" => format!("({} * 4) + {}", within("year")?, parts("quarter")),
        "month" => format!("({} * 12) + {}", within("year")?, parts("month")),
        "day" => format!(
            "((to_milliseconds((CAST(CAST({second} AS TIMESTAMP) AS DATE) - CAST(CAST({first} AS TIMESTAMP) AS DATE)))) / 86400000)"
        ),
        "week" => format!(
            "({} / 7 + case when dow(CAST({first} AS TIMESTAMP)) <= dow(CAST({second} AS TIMESTAMP)) then case when {first} <= {second} then 0 else -1 end else case when {first} <= {second} then 1 else 0 end end)",
            within("day")?
        ),
        "hour" => format!("({} * 24 + {})", within("day")?, parts("hour")),
        "minute" => format!("({} * 60 + {})", within("hour")?, parts("minute")),
        "second" => format!("({} * 60 + {})", within("minute")?, parts("second")),
        "millisecond" => {
            format!("(to_milliseconds((CAST({second} AS TIMESTAMP) - CAST({first} AS TIMESTAMP))))")
        }
        _ => return None,
    })
}

/// `api`: what a model asks of dbt's API, which is only the adapter's column types; the rest of
/// it is not defined.
struct Api(Family);

impl Object for Api {
    fn type_name(&self) -> &'static str {
        "_Api"
    }

    fn attr(&self, name: &str) -> Option<Value> {
        (name == "Column").then(|| Value::Object(Rc::new(ApiColumn(self.0))))
    }
}

struct ApiColumn(Family);

impl Object for ApiColumn {
    fn type_name(&self) -> &'static str {
        "_Column"
    }

    fn attr(&self, _: &str) -> Option<Value> {
        None
    }

    fn method(
        &self,
        _: &mut dyn Callable,
        name: &str,
        args: &[Value],
        kwargs: &Kwargs,
    ) -> Option<Result<Value, Error>> {
        Some(match name {
            "translate_type" => bind("translate_type", &["dtype"], 1, args, kwargs).map(|bound| {
                Value::from(
                    self.0
                        .translate_type(&bound[0].map(Value::text).unwrap_or_default()),
                )
            }),
            "numeric_type" => bind(
                "numeric_type",
                &["dtype", "precision", "scale"],
                3,
                args,
                kwargs,
            )
            .map(|bound| {
                let given = |at: usize| {
                    bound[at]
                        .filter(|value| !matches!(value, Value::None))
                        .map(Value::text)
                };
                Value::from(self.0.numeric_type(
                    &given(0).unwrap_or_default(),
                    given(1).as_deref(),
                    given(2).as_deref(),
                ))
            }),
            "string_type" => bind("string_type", &["size"], 1, args, kwargs).map(|bound| {
                Value::from(
                    self.0
                        .string_type(&bound[0].map(Value::text).unwrap_or_default()),
                )
            }),
            _ => return None,
        })
    }
}

/// dbt's own cross-database macros, each with its parameters and how many a call must give: dbt
/// gives them as `dbt.date_trunc` and by their plain names, through its global macro namespace.
const DBT_MACROS: &[(&str, &[&str], usize)] = &[
    ("date_trunc", &["datepart", "date"], 2),
    (
        "dateadd",
        &["datepart", "interval", "from_date_or_timestamp"],
        3,
    ),
    ("datediff", &["first_date", "second_date", "datepart"], 3),
    ("last_day", &["date", "datepart"], 2),
    ("cast", &["field", "type"], 2),
    ("safe_cast", &["field", "type"], 2),
    ("concat", &["fields"], 1),
    ("hash", &["field"], 1),
    (
        "split_part",
        &["string_text", "delimiter_text", "part_number"],
        3,
    ),
    ("replace", &["field", "old_chars", "new_chars"], 3),
    ("length", &["expression"], 1),
    ("any_value", &["expression"], 1),
    ("bool_or", &["expression"], 1),
    ("escape_single_quotes", &["expression"], 1),
    ("right", &["string_text", "length_expression"], 2),
    ("position", &["substring_text", "string_text"], 2),
    (
        "listagg",
        &["measure", "delimiter_text", "order_by_clause", "limit_num"],
        1,
    ),
    ("string_literal", &["value"], 1),
    ("date_spine", &["datepart", "start_date", "end_date"], 3),
    ("current_timestamp", &[], 0),
    ("type_string", &[], 0),
    ("type_int", &[], 0),
    ("type_bigint", &[], 0),
    ("type_numeric", &[], 0),
    ("type_float", &[], 0),
    ("type_boolean", &[], 0),
    ("type_timestamp", &[], 0),
];

/// The macro namespace of dbt's own macros, which dbt's dispatch searches after the project.
const DBT: &str = "dbt";

/// What `dbt.listagg` gives as its delimiter when the call gives none.
const LISTAGG_DELIMITER: &str = "','";

/// dbt's own macro `name` as the adapter's family writes it: what dbt's dispatch finds in dbt.
fn dbt_own(family: Family, name: &'static str) -> Value {
    native(name, move |call, args, kwargs| {
        dbt_macro(family, call, name, args, kwargs).unwrap_or(Ok(Value::Undefined))
    })
}

/// A call of one of dbt's own macros, by its plain name or as `dbt.name`, as dbt makes it: the
/// macro passes its arguments in order, with its defaults, to `adapter.dispatch(name, 'dbt')`, so
/// a project's or a package's `<adapter>__name` or `default__name` writes it where the search
/// finds one before dbt. `None` for a name that is not one of dbt's macros.
fn dispatched(
    adapter: &Adapter,
    call: &mut dyn Callable,
    name: &str,
    args: &[Value],
    kwargs: &Kwargs,
) -> Option<Result<Value, Error>> {
    let &(_, params, required) = DBT_MACROS.iter().find(|(known, ..)| *known == name)?;
    Some(
        bind(name, params, required, args, kwargs).and_then(|bound| {
            let given: Vec<Value> = bound
                .iter()
                .enumerate()
                .map(|(at, value)| match (value, name, at) {
                    (Some(value), ..) => (*value).clone(),
                    (None, "listagg", 1) => Value::from(LISTAGG_DELIMITER),
                    (None, ..) => Value::None,
                })
                .collect();
            call.call_value(&adapter.dispatch(name, Some(DBT)), &given, &[])
        }),
    )
}

/// A call of one of dbt's own macros, written as the profile's adapter writes it, or `None` for
/// a name that is not one of them.
fn dbt_macro(
    family: Family,
    call: &mut dyn Callable,
    name: &str,
    args: &[Value],
    kwargs: &Kwargs,
) -> Option<Result<Value, Error>> {
    let &(_, params, required) = DBT_MACROS.iter().find(|(known, ..)| *known == name)?;
    Some(bind(name, params, required, args, kwargs).and_then(|bound| {
        let text = |at: usize| bound[at].map(Value::text).unwrap_or_default();
        Ok(Value::from(match name {
            "date_trunc" => family.date_trunc(&text(0), &text(1)),
            "dateadd" => family.dateadd(&text(0), &text(1), &text(2)),
            // A part dbt would refuse, or render from what Konstruct cannot read, and an adapter
            // Konstruct writes no form for, give a stand-in that reads both dates, so the model
            // keeps its lineage and the render says it guessed.
            "datediff" => family
                .datediff(&text(0), &text(1), &text(2))
                .unwrap_or_else(|| {
                    call.guess();
                    format!("konstruct_macro({}, {})", text(0), text(1))
                }),
            "last_day" => format!("last_day({})", text(0)),
            "cast" => format!("cast({} as {})", text(0), text(1)),
            "safe_cast" => format!("try_cast({} as {})", text(0), text(1)),
            "concat" => {
                let fields = bound[0]
                    .and_then(Value::items)
                    .ok_or_else(|| type_error("concat needs a list"))?;
                fields.iter().map(Value::text).collect::<Vec<_>>().join(" || ")
            }
            "hash" => format!("md5(cast({} as varchar))", text(0)),
            "split_part" => format!("split_part({}, {}, {})", text(0), text(1), text(2)),
            "replace" => {
                let function = if family == Family::Teradata {
                    "oreplace"
                } else {
                    "replace"
                };
                format!("{function}({}, {}, {})", text(0), text(1), text(2))
            }
            "length" => format!("length({})", text(0)),
            "right" => format!("right({}, {})", text(0), text(1)),
            "position" => format!("position({} in {})", text(0), text(1)),
            "any_value" => format!("any_value({})", text(0)),
            "bool_or" => format!("bool_or({})", text(0)),
            "listagg" => {
                let delimiter = bound[1].map_or_else(|| LISTAGG_DELIMITER.to_string(), Value::text);
                format!("string_agg({}, {delimiter})", text(0))
            }
            "string_literal" => format!("'{}'", text(0).replace('\'', "''")),
            "escape_single_quotes" => text(0).replace('\'', "''"),
            "date_spine" => format!(
                "select cast(spine as date) as date_{} from generate_series(cast({} as timestamp), cast({} as timestamp), interval 1 {}) as t(spine)",
                text(0),
                text(1),
                text(2),
                text(0)
            ),
            "current_timestamp" => "current_timestamp".to_string(),
            other => family.data_type(other).unwrap_or_default(),
        }))
    }))
}

/// `dbt`, the namespace of dbt's own cross-database macros.
struct DbtBuiltins(Rc<Adapter>);

impl Object for DbtBuiltins {
    fn type_name(&self) -> &'static str {
        "_DbtBuiltins"
    }

    fn attr(&self, _: &str) -> Option<Value> {
        None
    }

    fn method(
        &self,
        call: &mut dyn Callable,
        name: &str,
        args: &[Value],
        kwargs: &Kwargs,
    ) -> Option<Result<Value, Error>> {
        dispatched(&self.0, call, name, args, kwargs)
    }
}

/// The names dbt's context gives every model and macro (its documented Jinja functions and
/// variables), with those Jinja binds itself in a macro or a loop, whether Konstruct gives them a
/// stand-in or leaves them undefined: a package of one of these names would give the name a value
/// dbt never does, so it is not used.
const DBT_CONTEXT: &[&str] = &[
    "adapter",
    "api",
    "as_bool",
    "as_native",
    "as_number",
    "as_text",
    "builtins",
    "caller",
    "column",
    "compiled_code",
    "config",
    "context",
    "database",
    "database_schemas",
    "dbt",
    "dbt_metadata_envs",
    "dbt_version",
    "debug",
    "defer_relation",
    "diff_of_two_dicts",
    "dispatch",
    "doc",
    "env_var",
    "exceptions",
    "execute",
    "flags",
    "fromjson",
    "fromyaml",
    "graph",
    "invocation_args_dict",
    "invocation_id",
    "is_incremental",
    "kwargs",
    "load_agate_table",
    "load_result",
    "local_md5",
    "log",
    "loop",
    "metric",
    "model",
    "modules",
    "post_hooks",
    "pre_hooks",
    "print",
    "project_name",
    "ref",
    "render",
    "results",
    "return",
    "run_query",
    "run_started_at",
    "schema",
    "schemas",
    "selected_resources",
    "self",
    "set",
    "set_strict",
    "should_full_refresh",
    "source",
    "sql",
    "sql_now",
    "statement",
    "store_raw_result",
    "store_result",
    "submission_method",
    "target",
    "this",
    "thread_id",
    "tojson",
    "toyaml",
    "try_or_compiler_error",
    "var",
    "varargs",
    "write",
    "zip",
    "zip_strict",
];

/// The macros of `files`, each top-level block of each file parsed and run on its own with dbt's
/// inert context, as dbt reads a macro file: what lies outside the blocks is not read, and a block
/// that does not parse costs only its own macro, which `unparsed` names with its file. All the
/// files' macros are defined in one module, which they read one another's names through.
fn load(
    files: &MacroFiles,
    host: &Rc<Host>,
    budget: &Rc<Budget>,
    unparsed: &mut Vec<Unparsed>,
) -> (Rc<Scope>, HashMap<String, Value>) {
    let scope = Scope::root();
    for file in &files.0 {
        let (found, declared) = blocks(&file.text);
        let mut defined: HashSet<&str> = HashSet::new();
        for block in found {
            let Ok(body) = parse(block.text) else {
                continue;
            };
            let mut interp = Interp::new(Rc::clone(host), Rc::clone(budget));
            if interp.run(&body, &scope).is_ok() && block.kind == "macro" {
                defined.extend(block.name);
            }
        }
        let mut named: HashSet<&str> = HashSet::new();
        let missing: Vec<String> = declared
            .into_iter()
            .filter(|name| !defined.contains(name) && named.insert(name))
            .map(str::to_string)
            .collect();
        if !missing.is_empty() {
            unparsed.push(Unparsed {
                path: file.path.clone(),
                macros: missing,
            });
        }
    }
    let defined = scope
        .locals()
        .into_iter()
        .filter(|(name, _)| !name.starts_with('_'))
        .collect();
    (scope, defined)
}

/// How many calls deep an override of `ref` or `source` is followed through its calls of itself
/// and of the other override: dbt's own chains (`ref('old')` sent on to `ref('new')`) are a step
/// or two, and one that goes deeper is one dbt would recurse in without end.
const OVERRIDE_DEPTH: usize = 8;

/// The most arguments, and the longest text of one, that a call an override makes may have and
/// still be followed: what a relation's name takes.
const COMPARED_ARGUMENTS: usize = 8;
const COMPARED_TEXT: usize = 1024;

/// Why a call of an override could not be followed, as [`Renderer::unfollowed`] names it.
#[derive(Clone, Copy)]
enum Unfollowed {
    /// It failed, read what the sandbox does not know or gave nothing.
    Unknown,
    /// A call beneath it was more than [`OVERRIDE_DEPTH`] calls deep.
    Depth,
    /// A call beneath it had arguments that are not a few plain values.
    Arguments,
}

impl Unfollowed {
    const ALL: [Unfollowed; 3] = [
        Unfollowed::Unknown,
        Unfollowed::Depth,
        Unfollowed::Arguments,
    ];

    fn name(self) -> &'static str {
        match self {
            Unfollowed::Unknown => "unknown",
            Unfollowed::Depth => "depth",
            Unfollowed::Arguments => "arguments",
        }
    }
}

/// How many calls of an override could not be followed, by [`Unfollowed`].
type Missed = Rc<Cell<[usize; 3]>>;

/// The calls of the project's overrides of `ref` and `source` that are running, outermost first,
/// each with its name and its arguments (None where they are not compared), and why the last
/// call beneath them that could not be followed could not. The overrides share one, so that a
/// call one makes of the other is followed as a call of itself is, and only the call the
/// template made resolves as dbt's own where a call beneath it cannot be followed.
#[derive(Default)]
struct Running {
    calls: RefCell<Vec<(&'static str, Option<Arguments>)>>,
    cause: Cell<Option<Unfollowed>>,
}

/// The project's macro `name` (`ref` or `source`) made to resolve as dbt's own `builtin` where it
/// cannot be followed: a call of it that fails, stands in for what the sandbox does not know (a
/// method of dbt's Relation, a var with no value) or gives nothing is counted in `missed` and
/// resolves as `builtin` does.
///
/// A call an override makes, of itself or of the other override, is followed as any other,
/// except one of the same override with the arguments of a call still running, where dbt would
/// recurse without end: that one resolves as `builtin` at once. Its arguments are compared only
/// when they are a few plain values (text, numbers, booleans, none), so the comparison costs next
/// to nothing; one with other arguments, or more than [`OVERRIDE_DEPTH`] calls deep, cannot be
/// followed, and nor can one that fails. Then the call the template made is not followed as a
/// whole: it resolves as `builtin` and is counted, once, as only the calls a template makes are,
/// under the override the template called and why the call beneath it could not be followed.
fn overridden(
    name: &'static str,
    own: Value,
    builtin: Value,
    missed: Missed,
    running: Rc<Running>,
) -> Value {
    native(name, move |call, args, kwargs| {
        let outermost = running.calls.borrow().is_empty();
        let given = Arguments::plain(args, kwargs);
        let unfollowed = |cause: Option<Unfollowed>| {
            if cause.is_some() {
                running.cause.set(cause);
            }
            Error::new("the override's call cannot be followed")
        };
        if outermost {
            running.cause.set(None);
        } else {
            let Some(given) = &given else {
                return Err(unfollowed(Some(Unfollowed::Arguments)));
            };
            let recursive = running.calls.borrow().iter().any(|(other, arguments)| {
                *other == name && arguments.as_ref().is_some_and(|other| other.is(given))
            });
            if recursive {
                return call.call_value(&builtin, args, kwargs);
            }
            if running.calls.borrow().len() >= OVERRIDE_DEPTH {
                return Err(unfollowed(Some(Unfollowed::Depth)));
            }
        }
        running.calls.borrow_mut().push((name, given));
        let followed = call.call_known(&own, args, kwargs);
        running.calls.borrow_mut().pop();
        let followed = followed
            .filter(|value| !matches!(value, Value::Undefined | Value::None))
            .filter(|value| !value.text().trim().is_empty());
        match followed {
            Some(value) => Ok(value),
            None if outermost => {
                let cause = running.cause.take().unwrap_or(Unfollowed::Unknown);
                let mut counts = missed.get();
                counts[cause as usize] += 1;
                missed.set(counts);
                call.call_value(&builtin, args, kwargs)
            }
            None => Err(unfollowed(None)),
        }
    })
}

/// The arguments of a call, each a plain value.
struct Arguments {
    args: Vec<Value>,
    kwargs: Vec<(String, Value)>,
}

impl Arguments {
    /// The arguments, where they are few and each is plain: text no longer than
    /// [`COMPARED_TEXT`], a number, a boolean or none.
    fn plain(args: &[Value], kwargs: &Kwargs) -> Option<Arguments> {
        let plain = |value: &Value| match value {
            Value::Undefined | Value::None | Value::Bool(_) | Value::Int(_) | Value::Float(_) => {
                true
            }
            Value::Str(text) | Value::Safe(text) => text.len() <= COMPARED_TEXT,
            _ => false,
        };
        let few = args.len() + kwargs.len() <= COMPARED_ARGUMENTS;
        (few && args.iter().all(plain) && kwargs.iter().all(|(_, value)| plain(value))).then(|| {
            Arguments {
                args: args.to_vec(),
                kwargs: kwargs.to_vec(),
            }
        })
    }

    /// Whether `other` is the same arguments, in Jinja's equality.
    fn is(&self, other: &Arguments) -> bool {
        self.args.len() == other.args.len()
            && self.args.iter().zip(&other.args).all(|(a, b)| a.equals(b))
            && self.kwargs.len() == other.kwargs.len()
            && self.kwargs.iter().all(|(name, value)| {
                other
                    .kwargs
                    .iter()
                    .any(|(given, other)| given == name && value.equals(other))
            })
    }
}

impl Renderer {
    pub fn new(tables: Tables, adapter_type: &str, macros: Macros) -> Renderer {
        let tables = Rc::new(tables);
        let flat: Rc<RefCell<HashMap<String, Value>>> = Rc::default();
        let by_package: Rc<RefCell<HashMap<String, HashMap<String, Value>>>> = Rc::default();
        let variables: HashMap<String, Value> = macros.variables.iter().cloned().collect();
        let mut names = builtins::globals();
        let mut add = |name: &str, value: Value| {
            names.insert(name.to_string(), value);
        };
        let by = Rc::clone(&tables);
        add(
            "ref",
            native("ref", move |_, args, _| {
                let given: Vec<&str> = args.iter().filter_map(Value::as_str).collect();
                let found = match given.as_slice() {
                    [package, name, ..] => by
                        .by_package
                        .get(&((*package).to_string(), (*name).to_string()))
                        .cloned()
                        .unwrap_or_else(|| (*name).to_string()),
                    [name] => by
                        .relations
                        .get(*name)
                        .cloned()
                        .unwrap_or_else(|| (*name).to_string()),
                    [] => by.relations.get("").cloned().unwrap_or_default(),
                };
                Ok(Value::from(found))
            }),
        );
        let by = Rc::clone(&tables);
        add(
            "source",
            native("source", move |_, args, kwargs| {
                let bound = bind("source", &["source_name", "table"], 2, args, kwargs)?;
                let (source, table) = (
                    bound[0].map(Value::text).unwrap_or_default(),
                    bound[1].map(Value::text).unwrap_or_default(),
                );
                let found = by.sources.get(&(source.clone(), table.clone())).cloned();
                Ok(Value::from(
                    found.unwrap_or_else(|| format!("{source}.{table}")),
                ))
            }),
        );
        add(
            "var",
            native("var", move |call, args, kwargs| {
                let bound = bind("var", &["name", "default"], 1, args, kwargs)?;
                let known = bound[0]
                    .and_then(Value::as_str)
                    .and_then(|name| variables.get(name));
                // dbt fails on a var with no value and no default; here it is none, a guess.
                if known.is_none() && bound[1].is_none() {
                    call.guess();
                }
                Ok(known
                    .cloned()
                    .or_else(|| bound[1].cloned())
                    .unwrap_or(Value::None))
            }),
        );
        add("config", Value::Object(Rc::new(Config)));
        add(
            "is_incremental",
            native("is_incremental", |_, args, kwargs| {
                bind("is_incremental", &[], 0, args, kwargs)?;
                Ok(Value::Bool(false))
            }),
        );
        add(
            "env_var",
            native("env_var", |call, args, kwargs| {
                let bound = bind("env_var", &["name", "default"], 1, args, kwargs)?;
                // The environment is never read: without a default, its value is a guess.
                if bound[1].is_none() {
                    call.guess();
                }
                Ok(bound[1].cloned().unwrap_or_else(|| Value::from("")))
            }),
        );
        let family = Family::of(adapter_type);
        let adapter = Rc::new(Adapter {
            kind: adapter_type.to_string(),
            family,
            macros: Rc::clone(&flat),
            packages: Rc::clone(&by_package),
            project: macros.project_name.clone(),
            search: macros.dispatch.iter().cloned().collect(),
        });
        add(
            "adapter",
            Value::Object(Rc::clone(&adapter) as Rc<dyn Object>),
        );
        add(
            "target",
            Value::Object(Rc::new(Target {
                kind: adapter_type.to_string(),
                name: macros.target_name.clone(),
                schema: macros.target_schema.clone(),
                database: macros.target_database.clone(),
            })),
        );
        add("execute", Value::Bool(false));
        add(
            "run_query",
            native("run_query", |_, _, _| Ok(Value::Undefined)),
        );
        add(
            "load_result",
            native("load_result", |_, _, _| Ok(Value::Undefined)),
        );
        add(
            "return",
            native("return", |call, args, kwargs| {
                let bound = bind("return", &["value"], 1, args, kwargs)?;
                call.give_back(bound[0].cloned().unwrap_or(Value::None))
            }),
        );
        add("log", native("log", |_, _, _| Ok(Value::from(""))));
        add("dbt_utils", Value::Object(Rc::new(Package(HashMap::new()))));
        add(
            "dbt",
            Value::Object(Rc::new(DbtBuiltins(Rc::clone(&adapter)))),
        );
        add("api", Value::Object(Rc::new(Api(family))));
        // dbt's own macros are seen by their plain names too, as dbt's global macro namespace
        // gives them, after the project's macros and the packages, which replace them.
        for &(name, ..) in DBT_MACROS {
            let adapter = Rc::clone(&adapter);
            add(
                name,
                native(name, move |call, args, kwargs| {
                    dispatched(&adapter, call, name, args, kwargs).unwrap_or(Ok(Value::Undefined))
                }),
            );
        }
        for undefined in ["exceptions", "this", "modules"] {
            add(undefined, Value::Undefined);
        }
        // dbt's own ref, source and config, as the project's overrides of them call them.
        let own_builtins: HashMap<String, Value> = ["ref", "source", "config"]
            .into_iter()
            .filter_map(|name| Some((name.to_string(), names.get(name)?.clone())))
            .collect();
        names.insert(
            "builtins".to_string(),
            Value::Object(Rc::new(Builtins(own_builtins.clone()))),
        );
        let budget = Rc::new(Budget::default());
        let mut modules = Vec::new();
        let base = Rc::new(Host {
            names: names.clone(),
            strict: false,
        });

        // Each package's macros under its name alone, as dbt gives them: only the project's own
        // macros are seen by their plain names, so no package redefines `ref`, `source` or one
        // of the project's macros for every model. A package named like a name of the context
        // (one Konstruct defines, or one of dbt's it leaves undefined), like the project or like
        // one of the project's macros would replace that name, so it is not used; dbt_utils,
        // whose stand-in only keeps `dbt_utils.x()` rendering without the package, and dbt's own
        // macros by their plain names, which dbt looks up after the packages, give way.
        let mut unparsed = Vec::new();
        let (own_module, mut own) = load(&macros.own, &base, &budget, &mut unparsed);
        // The project's override of `ref` or `source` replaces dbt's for every model and macro,
        // as in dbt, except where a call of it cannot be followed.
        let mut overrides = Vec::new();
        let running = Rc::new(Running::default());
        for name in ["ref", "source"] {
            let (Some(given), Some(builtin)) = (own.get(name), own_builtins.get(name)) else {
                continue;
            };
            let missed = Missed::default();
            let value = overridden(
                name,
                given.clone(),
                builtin.clone(),
                Rc::clone(&missed),
                Rc::clone(&running),
            );
            own_module.set(name, value.clone());
            own.insert(name.to_string(), value);
            overrides.push((name.to_string(), missed));
        }
        modules.push(own_module);
        let mut context = names;
        let mut packages: HashMap<String, Value> = HashMap::new();
        let mut clashes = Vec::new();
        for (name, files) in &macros.packages {
            let placeholder =
                name == "dbt_utils" || DBT_MACROS.iter().any(|(known, ..)| known == name);
            if (context.contains_key(name) && !placeholder)
                || DBT_CONTEXT.contains(&name.as_str())
                || own.contains_key(name)
                || macros.project_name.as_deref() == Some(name.as_str())
            {
                clashes.push(name.clone());
                continue;
            }
            if packages.contains_key(name) {
                continue; // the first package of a name is the one read
            }
            let (module, defined) = load(files, &base, &budget, &mut unparsed);
            modules.push(module);
            by_package
                .borrow_mut()
                .insert(name.clone(), defined.clone());
            packages.insert(name.clone(), Value::Object(Rc::new(Package(defined))));
        }
        let macro_names = own.clone();
        if let Some(project) = &macros.project_name {
            by_package.borrow_mut().insert(project.clone(), own.clone());
            packages.insert(project.clone(), Value::Object(Rc::new(Package(own))));
        }
        // A macro reads names through its module, whose host was made before the packages: each
        // package, the project's own included, is set in every module, so that a macro calling
        // one by its namespace (`shop.table()`) gets what it returns, as a model does.
        for module in &modules {
            for (name, package) in &packages {
                if module.get(name).is_none() {
                    module.set(name, package.clone());
                }
            }
        }
        *flat.borrow_mut() = macro_names.clone();
        context.extend(macro_names);
        context.extend(packages);
        Renderer {
            host: Rc::new(Host {
                names: context,
                strict: false,
            }),
            base,
            modules,
            budget,
            clashes: {
                clashes.sort();
                clashes.dedup();
                clashes
            },
            unparsed,
            overrides,
        }
    }

    /// The macro files with macros that did not parse, each with those macros' names: dbt reads
    /// each top-level block of a file on its own, so the file's other macros are defined.
    pub fn unparsed(&self) -> &[Unparsed] {
        &self.unparsed
    }

    /// The project's overrides of `ref` and `source` with calls that could not be followed and
    /// resolved as dbt's own instead, each with why and how many, over every render so far: why
    /// is `unknown` (the call failed, read what the sandbox does not know or gave nothing),
    /// `depth` (a call beneath it was more than [`OVERRIDE_DEPTH`] calls deep) or `arguments` (a
    /// call beneath it had arguments other than a few plain values).
    pub fn unfollowed(&self) -> Vec<(String, &'static str, usize)> {
        self.overrides
            .iter()
            .flat_map(|(name, missed)| {
                let counts = missed.get();
                Unfollowed::ALL
                    .into_iter()
                    .filter(move |cause| counts[*cause as usize] > 0)
                    .map(move |cause| (name.clone(), cause.name(), counts[cause as usize]))
            })
            .collect()
    }

    /// The packages not used because each is named like a name of dbt's context (`ref`,
    /// `source`, `schema`, Jinja's own globals), like the project or like one of the project's
    /// macros, which it would replace.
    pub fn clashes(&self) -> &[String] {
        &self.clashes
    }

    /// A renderer of a template that sees only Jinja2's own globals and what it defines itself:
    /// none of dbt's context (`var`, `env_var`, `run_query`, `adapter`), no macro of a project or
    /// a package, and a name it does not define, or an undefined value it writes or calls, is an
    /// error rather than nothing.
    pub fn bare() -> Renderer {
        let host = Rc::new(Host {
            names: builtins::globals(),
            strict: true,
        });
        Renderer {
            host: Rc::clone(&host),
            base: host,
            modules: Vec::new(),
            budget: Rc::new(Budget::default()),
            clashes: Vec::new(),
            unparsed: Vec::new(),
            overrides: Vec::new(),
        }
    }

    pub fn render(&self, sql: &str) -> Result<String, Error> {
        self.render_guessed(sql).map(|(text, _)| text)
    }

    /// The rendered text, and how many times the render stood in for what it does not know: a
    /// name, attribute or macro nothing defines, a `var` with no value and no default, an
    /// `env_var` with no default, or the type of an adapter no one named. With none, the text is
    /// what dbt renders from the same vars and target.
    pub fn render_guessed(&self, sql: &str) -> Result<(String, usize), Error> {
        self.run(sql).map(|(text, interp)| (text, interp.guesses))
    }

    /// The rendered text, and the relations whose columns it asked the warehouse for
    /// (`adapter.get_columns_in_relation`), which a render without a warehouse cannot know: what
    /// the text builds from them (Fivetran's staging models write a NULL for each column a relation
    /// lacks) is not what dbt builds.
    pub fn render_asking(&self, sql: &str) -> Result<(String, Vec<String>), Error> {
        self.run(sql)
            .map(|(text, interp)| (text, interp.columns_asked))
    }

    fn run(&self, sql: &str) -> Result<(String, Interp), Error> {
        let body = parse(sql)?;
        let scope = Scope::root();
        let mut interp = Interp::new(Rc::clone(&self.host), Rc::clone(&self.budget));
        let text = interp.run(&body, &scope)?;
        Ok((text, interp))
    }
}

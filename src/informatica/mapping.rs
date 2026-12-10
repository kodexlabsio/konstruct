//! A mapping's instances as common table expressions, and each target as the statement that
//! writes it.

use std::cell::{Cell, RefCell};
use std::collections::{BTreeSet, HashMap, HashSet};

use serde::Serialize;

use super::MappingOut;
use super::expr::{Cx, translate};
use crate::flowsql::sql::{self, Quote};

#[derive(Clone, Debug)]
pub struct Port {
    pub name: String,
    /// `INPUT`, `OUTPUT`, `LOOKUP`, `MASTER`, `LOCAL VARIABLE`, `RETURN`.
    pub kinds: Vec<String>,
    pub expr: String,
    pub expr_type: String,
    pub group: String,
    /// Every other attribute of the port, by lower-case name.
    pub extra: HashMap<String, String>,
}

impl Port {
    fn has(&self, kind: &str) -> bool {
        self.kinds.iter().any(|k| k == kind)
    }

    fn is_output(&self) -> bool {
        self.has("OUTPUT")
    }

    /// Whether the port computes its value (not a pass-through of the input of its own name).
    fn computes(&self) -> bool {
        !self.expr.is_empty() && !self.expr.eq_ignore_ascii_case(&self.name)
    }
}

#[derive(Clone, Debug, Default)]
pub struct Trans {
    pub name: String,
    pub ttype: String,
    pub ports: Vec<Port>,
    pub attrs: HashMap<String, String>,
    /// Router and Union groups: name, type and expression.
    pub groups: Vec<(String, String, String)>,
    /// The first port of each name, lower-cased, so a name is found without a scan.
    pub by_name: HashMap<String, usize>,
}

impl Trans {
    pub fn new(
        name: String,
        ttype: String,
        ports: Vec<Port>,
        attrs: HashMap<String, String>,
        groups: Vec<(String, String, String)>,
    ) -> Self {
        let mut by_name = HashMap::new();
        for (i, p) in ports.iter().enumerate() {
            by_name.entry(p.name.to_ascii_lowercase()).or_insert(i);
        }
        Trans {
            name,
            ttype,
            ports,
            attrs,
            groups,
            by_name,
        }
    }

    fn port(&self, name: &str) -> Option<&Port> {
        self.by_name
            .get(&name.to_ascii_lowercase())
            .map(|&i| &self.ports[i])
    }

    fn attr(&self, name: &str) -> &str {
        self.attrs.get(name).map_or("", |v| v.trim())
    }
}

#[derive(Clone, Debug)]
pub struct Instance {
    pub name: String,
    pub transformation: String,
    pub ttype: String,
    pub itype: String,
    pub sources: Vec<String>,
}

#[derive(Clone, Debug)]
pub struct Connector {
    pub from: String,
    pub from_field: String,
    pub to: String,
    pub to_field: String,
}

#[derive(Clone, Debug, Default)]
pub struct Definition {
    /// The table the definition is of when that is not the name it goes by: a shortcut's object.
    pub table: String,
    pub owner: String,
    pub database_type: String,
    pub fields: Vec<String>,
}

#[derive(Clone, Debug, Default)]
pub struct Mapping {
    pub name: String,
    pub description: String,
    pub transformations: HashMap<String, Trans>,
    pub instances: Vec<Instance>,
    pub connectors: Vec<Connector>,
}

#[derive(Clone, Debug, Default)]
pub struct Folder {
    pub name: String,
    pub sources: HashMap<String, Definition>,
    pub targets: HashMap<String, Definition>,
    pub mapplets: HashMap<String, Mapping>,
    /// The reusable transformations of the folder, and the shortcuts to ones of another folder,
    /// which a mapping's own transformation of the same name takes the place of.
    pub transformations: HashMap<String, Trans>,
}

/// One table or file a mapping writes.
#[derive(Clone, Debug, Default, Serialize, PartialEq, Eq)]
pub struct Statement {
    pub target: String,
    pub sql: String,
    /// Written columns marked by what makes them: `normalized`, `row_dependent`.
    pub marks: Vec<(String, String)>,
}

/// The most levels of mapplets within mapplets.
const MAX_MAPPLET_DEPTH: usize = 6;

struct Node {
    name: String,
    /// What the instance is called in its definition: a source, a target, a transformation.
    definition: String,
    trans: Option<Trans>,
    ttype: String,
    sources: Vec<String>,
    /// An instance whose definition is not in the export: it is not a source, and nothing is
    /// known of what it makes.
    missing: bool,
}

/// The input ports and the output ports of a mapplet instance, each with the instance that holds it.
type MappletPorts = (HashMap<String, String>, HashMap<String, String>);

/// Mapplet instances replaced by their own instances, named `<mapplet instance>.<name>`.
fn flatten(
    folder: &Folder,
    m: &Mapping,
    prefix: &str,
    depth: usize,
    nodes: &mut Vec<Node>,
    conns: &mut Vec<Connector>,
    warnings: &mut Vec<String>,
) {
    // For each mapplet instance, its input and output ports and the instance that holds each.
    let mut ports: HashMap<String, MappletPorts> = HashMap::new();
    for inst in &m.instances {
        let name = format!("{prefix}{}", inst.name);
        if inst.itype == "MAPPLET" || inst.ttype == "mapplet" {
            match folder.mapplets.get(&inst.transformation) {
                Some(mapplet) if depth < MAX_MAPPLET_DEPTH => {
                    let first = nodes.len();
                    flatten(
                        folder,
                        mapplet,
                        &format!("{name}."),
                        depth + 1,
                        nodes,
                        conns,
                        warnings,
                    );
                    let (mut inputs, mut outputs) = (HashMap::new(), HashMap::new());
                    for node in &nodes[first..] {
                        let Some(t) = &node.trans else { continue };
                        let own = node.name.strip_prefix(&format!("{name}.")).unwrap_or("");
                        if own.contains('.') {
                            continue;
                        }
                        let target = match node.ttype.as_str() {
                            "input transformation" => &mut inputs,
                            "output transformation" => &mut outputs,
                            _ => continue,
                        };
                        for p in &t.ports {
                            target
                                .entry(p.name.to_ascii_lowercase())
                                .or_insert_with(|| node.name.clone());
                        }
                    }
                    ports.insert(inst.name.clone(), (inputs, outputs));
                }
                Some(_) => warnings.push(format!(
                    "mapplet `{}` nests too deeply and is not expanded",
                    inst.transformation
                )),
                None => warnings.push(format!(
                    "mapplet `{}` is not in the folder and is not expanded",
                    inst.transformation
                )),
            }
            continue;
        }
        let trans = m
            .transformations
            .get(&inst.transformation)
            .or_else(|| folder.transformations.get(&inst.transformation))
            .cloned();
        let defined = match inst.itype.as_str() {
            "SOURCE" => folder.sources.contains_key(&inst.transformation),
            "TARGET" => folder.targets.contains_key(&inst.transformation),
            _ => trans.is_some(),
        };
        if !defined {
            warnings.push(format!(
                "`{}` is an instance of `{}`, which is neither in the mapping nor in the folder, so it is not read and nothing it makes is known",
                name, inst.transformation
            ));
        }
        nodes.push(Node {
            name,
            definition: inst.transformation.clone(),
            trans,
            missing: !defined,
            ttype: inst.ttype.clone(),
            sources: inst
                .sources
                .iter()
                .map(|s| format!("{prefix}{s}"))
                .collect(),
        });
    }
    for c in &m.connectors {
        let from = match ports.get(&c.from) {
            Some((_, outputs)) => outputs.get(&c.from_field.to_ascii_lowercase()).cloned(),
            None => Some(format!("{prefix}{}", c.from)),
        };
        let to = match ports.get(&c.to) {
            Some((inputs, _)) => inputs.get(&c.to_field.to_ascii_lowercase()).cloned(),
            None => Some(format!("{prefix}{}", c.to)),
        };
        if let (Some(from), Some(to)) = (from, to) {
            conns.push(Connector {
                from,
                from_field: c.from_field.clone(),
                to,
                to_field: c.to_field.clone(),
            });
        }
    }
}

/// The most SQL one transformation's port may hold inline, past which the transformation is its own
/// CTE and what reads it names a column.
const INLINE_LIMIT: usize = 4096;
/// The most SQL one port of one transformation may be, past which the port is not read.
const SCOPE_LIMIT: usize = 8 << 10;
/// The most SQL one mapping may make.
pub const MAX_SQL: usize = 32 << 20;

struct Cte {
    name: String,
    columns: Option<Vec<String>>,
    body: String,
    deps: Vec<usize>,
}

#[derive(Clone, Debug)]
struct Ref {
    /// The CTEs `sql` reads from, which a statement that uses it selects from.
    ctes: Vec<usize>,
    sql: String,
    mark: Option<&'static str>,
    /// The conditions that hold of the rows it is in: a filter or a router group upstream, which
    /// the next statement made applies as its WHERE, so rows stay one set of rows.
    filters: Vec<Cond>,
}

/// A condition of a set of rows that a statement made later applies: a filter becomes its WHERE,
/// and a lookup's join (connected, so one match for each row) a join of its FROM.
#[derive(Clone, Debug, PartialEq)]
enum Cond {
    Filter(String),
    Join(String),
}

/// The joins and then the WHERE of `conds`, to follow a FROM.
fn tail(conds: &[Cond]) -> String {
    let mut text = String::new();
    for c in conds {
        if let Cond::Join(j) = c {
            text.push(' ');
            text.push_str(j);
        }
    }
    let wheres: Vec<&str> = conds
        .iter()
        .filter_map(|c| match c {
            Cond::Filter(f) => Some(f.as_str()),
            Cond::Join(_) => None,
        })
        .collect();
    if !wheres.is_empty() {
        text.push_str(&format!(" WHERE {}", wheres.join(" AND ")));
    }
    text
}

fn merge<T: PartialEq>(into: &mut Vec<T>, from: impl IntoIterator<Item = T>) {
    for item in from {
        if !into.contains(&item) {
            into.push(item);
        }
    }
}

/// The sql of each input of `inputs` that reads the same rows as `like`, by port name.
fn keys_of(inputs: &HashMap<String, Ref>, like: &Ref) -> Vec<(String, String)> {
    inputs
        .iter()
        .filter(|(_, r)| r.ctes == like.ctes && r.filters == like.filters)
        .map(|(k, r)| (k.clone(), r.sql.clone()))
        .collect()
}

/// What a name resolved to, with the CTEs it reads and the conditions it carries.
#[derive(Clone, Debug)]
struct Resolved {
    sql: String,
    mark: Option<&'static str>,
    used: Vec<usize>,
    filters: Vec<Cond>,
}

struct Shared<'a> {
    quote: Quote,
    lookups: HashMap<String, &'a Trans>,
    /// The CTE that holds each lookup SQL override, by the override's text: a lookup's subquery
    /// reads it by name, so what it selects is not read as correlated with the rows it is found for.
    sources: HashMap<String, String>,
}

impl Shared<'_> {
    fn lookup_source(&self, t: &Trans) -> Option<String> {
        let source = lookup_source(t, self.quote)?;
        Some(self.sources.get(&source).cloned().unwrap_or(source))
    }
}

/// The ports of one transformation as SQL: an input port is what feeds it, a port that computes
/// is its expression, and a name an expression uses is looked up here.
struct Scope<'a> {
    shared: &'a Shared<'a>,
    trans: &'a Trans,
    inputs: HashMap<String, Ref>,
    memo: RefCell<HashMap<String, Resolved>>,
    busy: RefCell<HashSet<String>>,
    used: RefCell<Vec<usize>>,
    filters: RefCell<Vec<Cond>>,
    mark: Cell<Option<&'static str>>,
    warnings: RefCell<Vec<String>>,
}

impl<'a> Scope<'a> {
    fn new(shared: &'a Shared<'a>, trans: &'a Trans, inputs: HashMap<String, Ref>) -> Self {
        Scope {
            shared,
            trans,
            inputs,
            memo: RefCell::default(),
            busy: RefCell::default(),
            used: RefCell::default(),
            filters: RefCell::default(),
            mark: Cell::new(None),
            warnings: RefCell::default(),
        }
    }

    fn note(&self, r: &Ref) {
        merge(&mut self.used.borrow_mut(), r.ctes.iter().copied());
        merge(&mut self.filters.borrow_mut(), r.filters.iter().cloned());
        if r.mark.is_some() && self.mark.get().is_none() {
            self.mark.set(r.mark);
        }
    }

    /// Runs `f` and returns what it alone used: its CTEs, its conditions and its mark. What it
    /// used is also added to what the scope has used, as if `f` had run without this.
    fn track<T>(&self, f: impl FnOnce() -> T) -> (T, Vec<usize>, Vec<Cond>, Option<&'static str>) {
        let (used, filters, mark) = (self.used.take(), self.filters.take(), self.mark.take());
        let value = f();
        let (new_used, new_filters, new_mark) =
            (self.used.take(), self.filters.take(), self.mark.get());
        let mut used = used;
        let mut filters = filters;
        merge(&mut used, new_used.iter().copied());
        merge(&mut filters, new_filters.iter().cloned());
        *self.used.borrow_mut() = used;
        *self.filters.borrow_mut() = filters;
        self.mark.set(mark.or(new_mark));
        (value, new_used, new_filters, new_mark)
    }

    /// The SQL a port name stands for.
    fn resolve(&self, name: &str) -> Option<String> {
        crate::stack::deeper(|| self.resolve_inner(name))
    }

    fn resolve_inner(&self, name: &str) -> Option<String> {
        let key = name.to_ascii_lowercase();
        if let Some(found) = self.memo.borrow().get(&key).cloned() {
            if found.mark.is_some() && self.mark.get().is_none() {
                self.mark.set(found.mark);
            }
            merge(&mut self.used.borrow_mut(), found.used);
            merge(&mut self.filters.borrow_mut(), found.filters);
            return (!found.sql.is_empty()).then_some(found.sql);
        }
        let port = self.trans.port(name)?;
        if port.computes() {
            if !self.busy.borrow_mut().insert(key.clone()) {
                return None;
            }
            let ahead = self.read_ahead(port);
            let (sql, used, filters, mark) = self.track(|| {
                if !ahead.is_empty() {
                    // The row's ports are evaluated in order: a variable read before it is set
                    // holds the value it was left with by the row before.
                    self.mark.set(Some("row_dependent"));
                    self.warnings.borrow_mut().push(format!(
                        "the port `{}` in `{}` reads {} before {} set, so it holds a value of the row before: it is marked row dependent and its formula is not kept",
                        port.name,
                        self.trans.name,
                        ahead.iter().map(|a| format!("`{a}`")).collect::<Vec<_>>().join(", "),
                        if ahead.len() == 1 { "it is" } else { "they are" }
                    ));
                    let mut args: Vec<String> = Vec::new();
                    for w in words(&port.expr) {
                        if w.eq_ignore_ascii_case(&port.name) {
                            continue;
                        }
                        if let Some(a) = self.resolve(&w).filter(|a| !args.contains(a)) {
                            args.push(a);
                        }
                    }
                    return format!("INFA_PREVIOUS_ROW({})", args.join(", "));
                }
                self.translate(&port.expr).unwrap_or_else(|error| {
                    self.warnings.borrow_mut().push(format!(
                        "the expression of port `{}` in `{}` is not read ({error}); it is opaque with lineage to the ports it names",
                        port.name, self.trans.name
                    ));
                    let args: Vec<String> =
                        words(&port.expr).iter().filter_map(|w| self.resolve(w)).collect();
                    format!("INFA_UNPARSED({})", args.join(", "))
                })
            });
            self.busy.borrow_mut().remove(&key);
            if sql.len() > SCOPE_LIMIT {
                self.warnings.borrow_mut().push(format!(
                    "the port `{}` in `{}` is built from ports so many times over that it is larger than {} KiB; it is not read",
                    port.name, self.trans.name, SCOPE_LIMIT >> 10
                ));
                self.memo.borrow_mut().insert(
                    key,
                    Resolved {
                        sql: String::new(),
                        mark: None,
                        used: Vec::new(),
                        filters: Vec::new(),
                    },
                );
                return None;
            }
            self.memo.borrow_mut().insert(
                key,
                Resolved {
                    sql: sql.clone(),
                    mark,
                    used,
                    filters,
                },
            );
            return Some(sql);
        }
        let Some(found) = self.inputs.get(&key).cloned() else {
            if !port.has("INPUT") {
                return None;
            }
            // PowerCenter gives a port nothing feeds the value NULL, whatever a column of the same
            // name is upstream.
            self.warnings.borrow_mut().push(format!(
                "the input port `{}` in `{}` is not connected, so it is NULL",
                port.name, self.trans.name
            ));
            self.memo.borrow_mut().insert(
                key,
                Resolved {
                    sql: "NULL".to_string(),
                    mark: None,
                    used: Vec::new(),
                    filters: Vec::new(),
                },
            );
            return Some("NULL".to_string());
        };
        self.note(&found);
        Some(found.sql)
    }

    /// The variables the port's expression reads that are not yet set when the port is: itself, if
    /// it is a variable, and those after it.
    fn read_ahead(&self, port: &Port) -> Vec<String> {
        let ports = &self.trans.ports;
        let is_variable = |p: &Port| p.has("LOCAL VARIABLE") || p.has("VARIABLE");
        // Input ports are set first, then the variables in the order listed, then the outputs: only
        // a variable can read one that is not set yet.
        let Some(at) = self
            .trans
            .by_name
            .get(&port.name.to_ascii_lowercase())
            .copied()
            .filter(|_| is_variable(port))
        else {
            return Vec::new();
        };
        let mut found: Vec<String> = Vec::new();
        for w in words(&port.expr) {
            let Some(&j) = self.trans.by_name.get(&w.to_ascii_lowercase()) else {
                continue;
            };
            if is_variable(&ports[j])
                && j >= at
                && !found.iter().any(|f| f.eq_ignore_ascii_case(&w))
            {
                found.push(ports[j].name.clone());
            }
        }
        found
    }

    fn translate(&self, text: &str) -> Result<String, String> {
        let field = |n: &str| self.resolve(n);
        let lookup = |name: &str, args: &[String]| self.lookup(name, args);
        translate(
            text,
            &Cx {
                quote: self.shared.quote,
                field: &field,
                lookup: &lookup,
            },
        )
    }

    /// An unconnected lookup as a subquery: its return port, from its source, where its condition
    /// holds with each input port the argument in its place.
    fn lookup(&self, name: &str, args: &[String]) -> Option<String> {
        let t = self.shared.lookups.get(&name.to_ascii_lowercase())?;
        let source = self.shared.lookup_source(t)?;
        let ret = t
            .ports
            .iter()
            .find(|p| p.has("RETURN"))
            .or_else(|| t.ports.iter().find(|p| p.is_output() && p.has("LOOKUP")))?;
        let inputs: Vec<&Port> = t
            .ports
            .iter()
            .filter(|p| p.has("INPUT") && !p.has("LOOKUP"))
            .collect();
        let quote = self.shared.quote;
        let field = |n: &str| -> Option<String> {
            let port = t.port(n)?;
            if port.has("LOOKUP") {
                return Some(format!("lk.{}", sql::ident(&port.name, quote)));
            }
            let at = inputs.iter().position(|p| p.name.eq_ignore_ascii_case(n))?;
            args.get(at).cloned()
        };
        let none = |_: &str, _: &[String]| None;
        let condition = t.attr("lookup condition");
        let cond = if condition.is_empty() {
            "TRUE".to_string()
        } else {
            translate(
                condition,
                &Cx {
                    quote,
                    field: &field,
                    lookup: &none,
                },
            )
            .ok()?
        };
        Some(format!(
            "(SELECT lk.{} FROM {source} AS lk WHERE {cond})",
            sql::ident(&ret.name, quote)
        ))
    }
}

/// The identifiers an expression's text holds, outside strings.
fn words(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut word = String::new();
    let mut quote: Option<char> = None;
    for c in text.chars().chain(std::iter::once(' ')) {
        match quote {
            Some(q) => {
                if c == q {
                    quote = None;
                }
            }
            None if c == '\'' => quote = Some('\''),
            None if c.is_alphanumeric() || c == '_' => word.push(c),
            None => {
                if !word.is_empty() && !word.chars().next().is_some_and(|f| f.is_ascii_digit()) {
                    out.push(std::mem::take(&mut word));
                }
                word.clear();
            }
        }
    }
    out
}

fn lookup_source(t: &Trans, quote: Quote) -> Option<String> {
    let over = t.attr("lookup sql override");
    if !over.is_empty() {
        return sql::single_query(over).map(|q| format!("({q})"));
    }
    let table = t.attr("lookup table name");
    if table.is_empty() {
        return None;
    }
    sql::table_name(table, quote)
}

fn definition_table(def: &Definition, name: &str, quote: Quote) -> String {
    let name = if def.table.is_empty() {
        name
    } else {
        &def.table
    };
    if def.database_type.to_ascii_lowercase().contains("flat file") {
        return sql::file_relation("csv", name, quote);
    }
    let full = if def.owner.is_empty() {
        name.to_string()
    } else {
        format!("{}.{name}", def.owner)
    };
    sql::table_name(&full, quote).unwrap_or_else(|| sql::ident(name, quote))
}

fn dialect_of(database_type: &str) -> Option<&'static str> {
    let lower = database_type.to_ascii_lowercase();
    match () {
        () if lower.contains("oracle") => Some("oracle"),
        () if lower.contains("sql server") => Some("tsql"),
        () if lower.contains("teradata") => Some("teradata"),
        () if lower.contains("snowflake") => Some("snowflake"),
        () if lower.contains("postgres") => Some("postgres"),
        () if lower.contains("mysql") => Some("mysql"),
        () if lower.contains("redshift") => Some("redshift"),
        () if lower.contains("bigquery") => Some("bigquery"),
        () => None,
    }
}

fn cte_name(node: &str, n: usize) -> String {
    let clean: String = node
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() {
                c.to_ascii_lowercase()
            } else {
                '_'
            }
        })
        .collect();
    format!("i_{clean}_{n}")
}

/// A port that feeds an instance, and the instance and port it is read from.
type Feed = (String, (String, String));

struct Compiler<'a> {
    folder: &'a Folder,
    shared: &'a Shared<'a>,
    nodes: &'a [Node],
    node_index: HashMap<&'a str, usize>,
    by_target: HashMap<(String, String), (String, String)>,
    /// What feeds each instance, by the instance's name, so reading the inputs of one costs its own.
    inbound: HashMap<String, Vec<Feed>>,
    sql_bytes: usize,
    over: bool,
    ctes: Vec<Cte>,
    /// What each output port of an instance is, as an operand.
    fields: HashMap<(String, String), Ref>,
    warnings: Vec<String>,
    statements: Vec<Statement>,
}

impl Compiler<'_> {
    fn id(&self, name: &str) -> String {
        sql::ident(name, self.shared.quote)
    }

    fn add(
        &mut self,
        node: &str,
        columns: Option<Vec<String>>,
        body: String,
        deps: Vec<usize>,
    ) -> usize {
        let name = cte_name(node, self.ctes.len());
        self.sql_bytes += body.len();
        if self.sql_bytes > MAX_SQL {
            self.over = true;
        }
        self.ctes.push(Cte {
            name,
            columns,
            body,
            deps,
        });
        self.ctes.len() - 1
    }

    /// What an instance's output port holds, as an operand.
    fn upstream(&self, from: &str, field: &str) -> Option<Ref> {
        let key = field.to_ascii_lowercase();
        if let Some(r) = self.fields.get(&(from.to_string(), key)) {
            return Some(r.clone());
        }
        // A source definition's own field, read by its qualifier from its table.
        let node = &self.nodes[*self.node_index.get(from)?];
        (node.trans.is_none() && !node.missing).then(|| Ref {
            ctes: Vec::new(),
            sql: format!("{}.{}", self.id(from), self.id(field)),
            mark: None,
            filters: Vec::new(),
        })
    }

    fn inputs_of(&self, node: &str) -> HashMap<String, Ref> {
        let mut out = HashMap::new();
        for (field, (from, from_field)) in self.inbound.get(node).into_iter().flatten() {
            if let Some(r) = self.upstream(from, from_field) {
                out.insert(field.clone(), r);
            }
        }
        out
    }

    /// The rows a joiner reads on each side, with the filters and joins they carry made part of
    /// the side: a filter applied after an outer join would drop the rows the join keeps.
    fn seal(&mut self, node: &str, inputs: &mut HashMap<String, Ref>) {
        let mut keys: Vec<String> = inputs
            .iter()
            .filter(|(_, r)| !r.filters.is_empty())
            .map(|(k, _)| k.clone())
            .collect();
        keys.sort();
        let mut made: Vec<(Vec<usize>, Vec<Cond>, usize)> = Vec::new();
        for key in keys {
            let r = inputs[&key].clone();
            let at = made
                .iter()
                .position(|(c, f, _)| *c == r.ctes && *f == r.filters);
            let cte = match at {
                Some(i) => made[i].2,
                None => {
                    let mut items: Vec<String> = keys_of(inputs, &r)
                        .into_iter()
                        .map(|(k, sql)| format!("{sql} AS {}", self.id(&k)))
                        .collect();
                    items.sort();
                    let from = self.tables_where(&r.ctes, &r.filters);
                    let cte = self.add(
                        &format!("{node}_side"),
                        None,
                        format!("SELECT {}{from}", items.join(", ")),
                        r.ctes.clone(),
                    );
                    made.push((r.ctes.clone(), r.filters.clone(), cte));
                    cte
                }
            };
            inputs.insert(
                key.clone(),
                Ref {
                    ctes: vec![cte],
                    sql: format!("{}.{}", self.ctes[cte].name, self.id(&key)),
                    mark: r.mark,
                    filters: Vec::new(),
                },
            );
        }
    }

    /// The condition that keeps what an update strategy loads as an insert or an update, when its
    /// expression can say a row is deleted or rejected.
    fn keeps_inserts_and_updates(&mut self, trans: &Trans) -> Option<String> {
        let text = trans.attr("update strategy expression");
        let upper = text.to_ascii_uppercase();
        if !(upper.contains("DD_DELETE") || upper.contains("DD_REJECT")) {
            return None;
        }
        let mut numbered = String::new();
        let mut word = String::new();
        let flush = |word: &mut String, out: &mut String| {
            out.push_str(match word.to_ascii_uppercase().as_str() {
                "DD_INSERT" => "0",
                "DD_UPDATE" => "1",
                "DD_DELETE" => "2",
                "DD_REJECT" => "3",
                _ => word.as_str(),
            });
            word.clear();
        };
        let mut quote: Option<char> = None;
        for c in text.chars() {
            if let Some(q) = quote {
                numbered.push(c);
                if c == q {
                    quote = None;
                }
            } else if c.is_ascii_alphanumeric() || c == '_' {
                word.push(c);
            } else {
                flush(&mut word, &mut numbered);
                if c == '\'' || c == '"' {
                    quote = Some(c);
                }
                numbered.push(c);
            }
        }
        flush(&mut word, &mut numbered);
        Some(format!("({numbered}) <> 2 AND ({numbered}) <> 3"))
    }

    fn tables_clause(&self, used: &[usize]) -> String {
        if used.is_empty() {
            return String::new();
        }
        let names: Vec<String> = used.iter().map(|&i| self.ctes[i].name.clone()).collect();
        format!(" FROM {}", names.join(" CROSS JOIN "))
    }

    /// `FROM` what is used, the joins of its rows and `WHERE` their filters.
    fn tables_where(&self, used: &[usize], conds: &[Cond]) -> String {
        let mut text = self.tables_clause(used);
        if used.is_empty() && conds.iter().any(|c| matches!(c, Cond::Join(_))) {
            text.push_str(" FROM (SELECT 1 AS one) AS one_row");
        }
        text.push_str(&tail(conds));
        text
    }

    fn render(&self, roots: &[usize], final_select: &str) -> String {
        let mut needed = BTreeSet::new();
        let mut stack: Vec<usize> = roots.to_vec();
        while let Some(at) = stack.pop() {
            if needed.insert(at) {
                stack.extend(self.ctes[at].deps.iter().copied());
            }
        }
        // A lookup's source is read by name from inside a subquery, so it is a dependency of
        // whichever text names it.
        let sources: Vec<usize> = (0..self.ctes.len())
            .filter(|&i| {
                self.shared
                    .sources
                    .values()
                    .any(|n| *n == self.ctes[i].name)
            })
            .collect();
        for i in sources {
            let name = &self.ctes[i].name;
            let named = |text: &str| {
                text.match_indices(name.as_str()).any(|(at, m)| {
                    !text[at + m.len()..]
                        .starts_with(|c: char| c.is_ascii_alphanumeric() || c == '_')
                })
            };
            if !needed.contains(&i)
                && (named(final_select) || needed.iter().any(|&n| named(&self.ctes[n].body)))
            {
                needed.insert(i);
            }
        }
        needed
            .iter()
            .map(|&i| {
                let c = &self.ctes[i];
                match &c.columns {
                    Some(cols) => format!(
                        "{} ({}) AS ({})",
                        c.name,
                        cols.iter()
                            .map(|n| self.id(n))
                            .collect::<Vec<_>>()
                            .join(", "),
                        c.body
                    ),
                    None => format!("{} AS ({})", c.name, c.body),
                }
            })
            .collect::<Vec<_>>()
            .join(", ")
    }

    fn register(
        &mut self,
        node: &str,
        ports: &[(String, usize)],
        marks: Vec<(usize, String, &'static str)>,
    ) {
        for (field, cte) in ports {
            let key = field.to_ascii_lowercase();
            let mark = marks
                .iter()
                .find(|(c, f, _)| c == cte && f.eq_ignore_ascii_case(field))
                .map(|m| m.2);
            let sql = format!("{}.{}", self.ctes[*cte].name, self.id(field));
            self.fields.insert(
                (node.to_string(), key),
                Ref {
                    ctes: vec![*cte],
                    sql,
                    mark,
                    filters: Vec::new(),
                },
            );
        }
    }

    fn register_refs(&mut self, node: &str, ports: Vec<(String, Ref)>) {
        for (field, r) in ports {
            self.fields
                .insert((node.to_string(), field.to_ascii_lowercase()), r);
        }
    }

    fn warn(&mut self, message: String) {
        if self.warnings.len() < 200 {
            self.warnings.push(message);
        }
    }

    fn drain(&mut self, scope: &Scope) {
        let mut w = scope.warnings.borrow_mut();
        let taken: Vec<String> = w.drain(..).collect();
        drop(w);
        for message in taken {
            self.warn(message);
        }
    }

    /// The select items of the output ports of a transformation, and the marks they carry.
    fn items(
        &mut self,
        scope: &Scope,
        outputs: &[&Port],
    ) -> (Vec<String>, Vec<(String, Option<&'static str>)>) {
        let mut items = Vec::new();
        let mut marks = Vec::new();
        for p in outputs {
            scope.mark.set(None);
            let value = scope.resolve(&p.name).unwrap_or_else(|| {
                self.warn(format!(
                    "port `{}` of `{}` has no input and no expression",
                    p.name, scope.trans.name
                ));
                "NULL".to_string()
            });
            marks.push((p.name.clone(), scope.mark.get()));
            items.push(format!("{value} AS {}", self.id(&p.name)));
        }
        (items, marks)
    }

    fn finish(
        &mut self,
        node: &Node,
        scope: &Scope,
        body: impl FnOnce(&Self, &str) -> String,
        outputs: &[&Port],
        marks: &[(String, Option<&'static str>)],
    ) {
        let used = scope.used.borrow().clone();
        let from = self.tables_where(&used, &scope.filters.borrow());
        let text = body(self, &from);
        let cte = self.add(&node.name, None, text, used);
        let ports: Vec<(String, usize)> = outputs.iter().map(|p| (p.name.clone(), cte)).collect();
        let marked = marks
            .iter()
            .filter_map(|(name, m)| m.map(|m| (cte, name.clone(), m)))
            .collect();
        self.register(&node.name, &ports, marked);
        self.drain(scope);
    }

    fn compile_node(&mut self, i: usize) {
        let node = &self.nodes[i];
        let Some(trans) = node.trans.as_ref() else {
            return;
        };
        let kind = if trans.attr("@template") == "union transformation" {
            "union transformation"
        } else {
            node.ttype.as_str()
        };
        let shared = self.shared;
        let mut inputs = self.inputs_of(&node.name);
        if kind == "joiner" {
            self.seal(&node.name, &mut inputs);
        }
        let scope = Scope::new(shared, trans, inputs);
        // The ports of a mapplet's input and output transformations all pass data on.
        let passes = matches!(kind, "input transformation" | "output transformation");
        let outputs: Vec<&Port> = trans
            .ports
            .iter()
            .filter(|p| passes || p.is_output())
            .collect();
        match kind {
            "source qualifier" | "application source qualifier" | "xml source qualifier" => {
                self.qualifier(node, trans)
            }
            "expression" | "input transformation" | "output transformation" | "mapplet" => {
                self.inline(node, &scope, &outputs, None);
            }
            "update strategy" => {
                let condition = self.keeps_inserts_and_updates(trans);
                self.inline(node, &scope, &outputs, condition.as_deref());
            }
            "filter" => {
                let condition = trans.attr("filter condition");
                self.inline(
                    node,
                    &scope,
                    &outputs,
                    (!condition.is_empty()).then_some(condition),
                );
            }
            "aggregator" => {
                let (items, marks) = self.items(&scope, &outputs);
                let group: Vec<String> = trans
                    .ports
                    .iter()
                    .filter(|p| p.expr_type == "GROUPBY")
                    .filter_map(|p| scope.resolve(&p.name))
                    .collect();
                // A port that only passes a value on, and is not grouped on, holds the last row's.
                let items: Vec<String> = items
                    .into_iter()
                    .zip(outputs.iter())
                    .map(|(item, p)| {
                        if p.computes() || p.expr_type == "GROUPBY" {
                            item
                        } else {
                            let value = item.rsplit_once(" AS ").map_or(item.as_str(), |(v, _)| v);
                            format!("INFA_LAST_ROW({value}) AS {}", self.id(&p.name))
                        }
                    })
                    .collect();
                self.finish(
                    node,
                    &scope,
                    |_, from| {
                        let mut s = format!("SELECT {}{from}", items.join(", "));
                        if !group.is_empty() {
                            s.push_str(&format!(" GROUP BY {}", group.join(", ")));
                        }
                        s
                    },
                    &outputs,
                    &marks,
                );
            }
            "sorter" => {
                let (items, marks) = self.items(&scope, &outputs);
                let mut keys: Vec<(&Port, String)> = trans
                    .ports
                    .iter()
                    .filter(|p| {
                        ["issortkey", "sortkey"].iter().any(|k| {
                            p.extra
                                .get(*k)
                                .is_some_and(|v| v.eq_ignore_ascii_case("yes"))
                        })
                    })
                    .map(|p| {
                        let descending = p
                            .extra
                            .get("sortdirection")
                            .is_some_and(|d| d.to_ascii_uppercase().starts_with("DESC"));
                        (
                            p,
                            if descending {
                                "DESC".to_string()
                            } else {
                                "ASC".to_string()
                            },
                        )
                    })
                    .collect();
                keys.sort_by_key(|(p, _)| {
                    p.extra
                        .get("sortkeyposition")
                        .and_then(|v| v.parse::<u32>().ok())
                        .unwrap_or(0)
                });
                let order: Vec<String> = keys
                    .iter()
                    .filter_map(|(p, d)| scope.resolve(&p.name).map(|v| format!("{v} {d}")))
                    .collect();
                self.finish(
                    node,
                    &scope,
                    |_, from| {
                        let mut s = format!("SELECT {}{from}", items.join(", "));
                        if !order.is_empty() {
                            s.push_str(&format!(" ORDER BY {}", order.join(", ")));
                        }
                        s
                    },
                    &outputs,
                    &marks,
                );
            }
            "joiner" => self.joiner(node, trans, &scope, &outputs),
            "lookup procedure" => self.lookup(node, trans, &scope, &outputs),
            "router" => self.router(node, trans, &scope),
            "union transformation" => self.union(node, trans),
            "normalizer" | "normalizer transformation" => {
                self.normalizer(node, trans, &scope, &outputs)
            }
            "sequence" | "sequence generator" => {
                let ports = outputs
                    .iter()
                    .map(|p| {
                        let label: String = p
                            .name
                            .to_ascii_uppercase()
                            .chars()
                            .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
                            .collect();
                        let r = Ref {
                            ctes: Vec::new(),
                            sql: format!("SEQUENCE_{label}()"),
                            mark: Some("row_dependent"),
                            filters: Vec::new(),
                        };
                        (p.name.clone(), r)
                    })
                    .collect();
                self.register_refs(&node.name, ports);
            }
            _ => self.opaque(node, trans, &scope, &outputs),
        }
    }

    /// A transformation that keeps its rows (an expression, a filter, a mapplet's ports): it makes
    /// no CTE. Each output port is its expression over what feeds it, and a filter's condition
    /// travels with the ports, so that every column of one set of rows reads from one CTE.
    fn inline(&mut self, node: &Node, scope: &Scope, outputs: &[&Port], condition: Option<&str>) {
        let (cond, cused, cfilters, _) = scope.track(|| condition.map(|c| scope.translate(c)));
        let cond = match cond {
            Some(Ok(sql)) => Some(sql),
            Some(Err(_)) => {
                self.warn(format!(
                    "the filter condition of `{}` is not read",
                    scope.trans.name
                ));
                None
            }
            None => None,
        };
        let mut ports = Vec::new();
        for p in outputs {
            let (value, mut used, mut filters, mark) = scope.track(|| scope.resolve(&p.name));
            let sql = value.unwrap_or_else(|| {
                self.warn(format!(
                    "port `{}` of `{}` has no input and no expression",
                    p.name, scope.trans.name
                ));
                "NULL".to_string()
            });
            merge(&mut used, cused.iter().copied());
            merge(&mut filters, cfilters.iter().cloned());
            if let Some(c) = &cond {
                merge(&mut filters, [Cond::Filter(c.clone())]);
            }
            ports.push((
                p.name.clone(),
                Ref {
                    ctes: used,
                    sql,
                    mark,
                    filters,
                },
            ));
        }
        let weight = ports
            .iter()
            .map(|(_, r)| {
                r.sql.len()
                    + r.filters
                        .iter()
                        .map(|c| match c {
                            Cond::Filter(t) | Cond::Join(t) => t.len(),
                        })
                        .sum::<usize>()
            })
            .max()
            .unwrap_or(0);
        if weight > INLINE_LIMIT {
            // What is written once however many ports read it: its own CTE.
            let (mut used, mut filters) = (Vec::new(), Vec::new());
            let mut items = Vec::new();
            let mut marks = Vec::new();
            for (name, r) in &ports {
                merge(&mut used, r.ctes.iter().copied());
                merge(&mut filters, r.filters.iter().cloned());
                items.push(format!("{} AS {}", r.sql, self.id(name)));
            }
            let from = self.tables_where(&used, &filters);
            let cte = self.add(
                &node.name,
                None,
                format!("SELECT {}{from}", items.join(", ")),
                used,
            );
            let names: Vec<(String, usize)> = ports.iter().map(|(n, _)| (n.clone(), cte)).collect();
            for (name, r) in &ports {
                if let Some(m) = r.mark {
                    marks.push((cte, name.clone(), m));
                }
            }
            self.register(&node.name, &names, marks);
        } else {
            self.register_refs(&node.name, ports);
        }
        self.drain(scope);
    }

    fn qualifier(&mut self, node: &Node, trans: &Trans) {
        let ports: Vec<&Port> = trans.ports.iter().collect();
        let over = trans.attr("sql query");
        if !over.is_empty() {
            if let Some(query) = sql::single_query(over) {
                let names: Vec<String> = ports.iter().map(|p| p.name.clone()).collect();
                let cte = self.add(&node.name, Some(names), query, Vec::new());
                let registered: Vec<(String, usize)> =
                    ports.iter().map(|p| (p.name.clone(), cte)).collect();
                self.register(&node.name, &registered, Vec::new());
                return;
            }
            self.warn(format!(
                "the SQL override of `{}` holds more than one statement and is not read",
                trans.name
            ));
        }
        let mut tables = Vec::new();
        for s in &node.sources {
            let Some(source) = self.node_index.get(s.as_str()).map(|&i| &self.nodes[i]) else {
                continue;
            };
            let name = source.definition.clone();
            let table = match self.folder.sources.get(&name) {
                Some(def) => definition_table(def, &name, self.shared.quote),
                None => self.id(&name),
            };
            tables.push(format!(
                "{table} AS {}",
                self.id(s.rsplit('.').next().unwrap_or(s))
            ));
        }
        let items: Vec<String> = ports
            .iter()
            .map(|p| {
                let from = self
                    .by_target
                    .get(&(node.name.clone(), p.name.to_ascii_lowercase()))
                    .cloned();
                match from {
                    Some((inst, field)) => format!(
                        "{}.{} AS {}",
                        self.id(inst.rsplit('.').next().unwrap_or(&inst)),
                        self.id(&field),
                        self.id(&p.name)
                    ),
                    None => match tables.len() {
                        1 => format!("{}.{} AS {0}", self.id(&node.sources[0]), self.id(&p.name)),
                        _ => format!("NULL AS {}", self.id(&p.name)),
                    },
                }
            })
            .collect();
        let mut body = format!(
            "SELECT {}{} FROM {}",
            if trans.attr("select distinct").eq_ignore_ascii_case("yes") {
                "DISTINCT "
            } else {
                ""
            },
            items.join(", "),
            tables.join(", ")
        );
        let conditions: Vec<String> = ["user defined join", "source filter"]
            .iter()
            .map(|k| trans.attr(k))
            .filter(|v| !v.is_empty())
            .map(|v| format!("({})", sql::embed(v)))
            .collect();
        if !conditions.is_empty() {
            body.push_str(&format!(" WHERE {}", conditions.join(" AND ")));
        }
        if tables.is_empty() {
            self.warn(format!(
                "source qualifier `{}` reads no source Konstruct knows",
                trans.name
            ));
            return;
        }
        let cte = self.add(&node.name, None, body, Vec::new());
        let registered: Vec<(String, usize)> =
            ports.iter().map(|p| (p.name.clone(), cte)).collect();
        self.register(&node.name, &registered, Vec::new());
    }

    fn joiner(&mut self, node: &Node, trans: &Trans, scope: &Scope, outputs: &[&Port]) {
        let (items, marks) = self.items(scope, outputs);
        let condition = trans.attr("join condition");
        let on = if condition.is_empty() {
            None
        } else {
            scope.translate(condition).ok()
        };
        if !condition.is_empty() && on.is_none() {
            self.warn(format!(
                "the join condition of `{}` is not read, so the join is not either",
                trans.name
            ));
            return self.opaque(node, trans, scope, outputs);
        }
        // Which side each upstream expression is on, by the ports that read it.
        let (mut master, mut detail): (Vec<usize>, Vec<usize>) = (Vec::new(), Vec::new());
        for p in trans.ports.iter().filter(|p| p.has("INPUT")) {
            if let Some(r) = scope.inputs.get(&p.name.to_ascii_lowercase()) {
                merge(
                    if p.has("MASTER") {
                        &mut master
                    } else {
                        &mut detail
                    },
                    r.ctes.iter().copied(),
                );
            }
        }
        if let ([m], [d]) = (master.as_slice(), detail.as_slice())
            && m == d
        {
            self.warn(format!(
                "both sides of the join `{}` read the same upstream, and a condition names its ports without telling the sides apart, so what it relates is not exact",
                trans.name
            ));
        }
        let kind = trans.attr("join type").to_ascii_lowercase();
        let used: Vec<usize> = master.iter().chain(detail.iter()).copied().collect();
        let name = |c: &Self, i: usize| c.ctes[i].name.clone();
        let from = match (master.as_slice(), detail.as_slice(), &on) {
            ([m], [d], Some(on)) => {
                let (m, d) = (name(self, *m), name(self, *d));
                if kind.contains("master outer") {
                    format!(" FROM {d} LEFT JOIN {m} ON {on}")
                } else if kind.contains("detail outer") {
                    format!(" FROM {m} LEFT JOIN {d} ON {on}")
                } else if kind.contains("full") {
                    format!(" FROM {m} FULL JOIN {d} ON {on}")
                } else {
                    format!(" FROM {m} INNER JOIN {d} ON {on}")
                }
            }
            _ => {
                let mut conditions: Vec<Cond> = on.iter().cloned().map(Cond::Filter).collect();
                conditions.extend(scope.filters.borrow().iter().cloned());
                self.tables_where(&used, &conditions)
            }
        };
        let from = match (master.as_slice(), detail.as_slice(), &on) {
            ([_], [_], Some(_)) => format!("{from}{}", tail(&scope.filters.borrow())),
            _ => from,
        };
        let text = format!("SELECT {}{from}", items.join(", "));
        let cte = self.add(&node.name, None, text, used);
        let ports: Vec<(String, usize)> = outputs.iter().map(|p| (p.name.clone(), cte)).collect();
        let marked = marks
            .iter()
            .filter_map(|(n, m)| m.map(|m| (cte, n.clone(), m)))
            .collect();
        self.register(&node.name, &ports, marked);
        self.drain(scope);
    }

    /// A connected lookup keeps its rows, so it makes no CTE: each port it returns reads from the
    /// lookup source joined to the rows it is found for, and the join travels with the port into
    /// the statement that uses it.
    fn lookup(&mut self, node: &Node, trans: &Trans, scope: &Scope, outputs: &[&Port]) {
        let Some(source) = self.shared.lookup_source(trans) else {
            self.warn(format!(
                "lookup `{}` names no table or SQL override Konstruct reads",
                trans.name
            ));
            return self.opaque(node, trans, scope, outputs);
        };
        let quote = self.shared.quote;
        let clean: String = node
            .name
            .chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() {
                    c.to_ascii_lowercase()
                } else {
                    '_'
                }
            })
            .collect();
        let alias = format!("lk_{clean}");
        let field = |n: &str| -> Option<String> {
            match trans.port(n) {
                Some(p) if p.has("LOOKUP") && !p.has("INPUT") => {
                    Some(format!("{alias}.{}", sql::ident(&p.name, quote)))
                }
                _ => scope.resolve(n),
            }
        };
        let none = |_: &str, _: &[String]| None;
        let condition = trans.attr("lookup condition");
        let (on, cused, cfilters, _) = scope.track(|| {
            if condition.is_empty() {
                "TRUE".to_string()
            } else {
                translate(
                    condition,
                    &Cx {
                        quote,
                        field: &field,
                        lookup: &none,
                    },
                )
                .unwrap_or_else(|error| {
                    scope.warnings.borrow_mut().push(format!(
                        "the lookup condition of `{}` is not read ({error}), so it is opaque with lineage to the ports it names",
                        trans.name
                    ));
                    let args: Vec<String> = words(condition).iter().filter_map(|w| field(w)).collect();
                    format!("INFA_UNPARSED({})", args.join(", "))
                })
            }
        });
        let join = Cond::Join(format!("LEFT JOIN {source} AS {alias} ON {on}"));
        let mut ports = Vec::new();
        for p in outputs {
            let returned = p.has("LOOKUP") && !p.has("INPUT");
            let (sql, mut used, mut filters, mark) = scope.track(|| {
                if returned {
                    format!("{alias}.{}", sql::ident(&p.name, quote))
                } else {
                    scope.resolve(&p.name).unwrap_or_else(|| "NULL".into())
                }
            });
            if returned {
                merge(&mut used, cused.iter().copied());
                merge(&mut filters, cfilters.iter().cloned());
                merge(&mut filters, [join.clone()]);
            }
            ports.push((
                p.name.clone(),
                Ref {
                    ctes: used,
                    sql,
                    mark,
                    filters,
                },
            ));
        }
        self.register_refs(&node.name, ports);
        self.drain(scope);
    }

    fn router(&mut self, node: &Node, trans: &Trans, scope: &Scope) {
        let input_group = trans
            .groups
            .iter()
            .find(|g| g.1 == "INPUT")
            .map(|g| g.0.clone())
            .unwrap_or_else(|| "INPUT".into());
        let inputs: Vec<&Port> = trans
            .ports
            .iter()
            .filter(|p| p.group.eq_ignore_ascii_case(&input_group) || p.group.is_empty())
            .collect();
        let outs: Vec<&(String, String, String)> = trans
            .groups
            .iter()
            .filter(|g| g.1.starts_with("OUTPUT"))
            .collect();
        // A condition that is not read still keeps rows out of its group, and out of the default
        // group, so it stands as an opaque condition on the ports it names.
        let condition = |text: &str, group: &str| {
            scope.translate(text).unwrap_or_else(|error| {
                scope.warnings.borrow_mut().push(format!(
                    "the condition of the group `{group}` in `{}` is not read ({error}), so it is opaque with lineage to the ports it names",
                    trans.name
                ));
                let args: Vec<String> = words(text).iter().filter_map(|w| scope.resolve(w)).collect();
                format!("INFA_UNPARSED({})", args.join(", "))
            })
        };
        let (conditions, cused, cfilters, _) = scope.track(|| {
            outs.iter()
                .filter(|g| !g.1.contains("DEFAULT") && !g.2.is_empty())
                .map(|g| condition(&g.2, &g.0))
                .collect::<Vec<String>>()
        });
        for g in &outs {
            let members: Vec<&Port> = trans
                .ports
                .iter()
                .filter(|p| p.group.eq_ignore_ascii_case(&g.0))
                .collect();
            let default = g.1.contains("DEFAULT");
            let (filter, gused, gfilters, _) = scope.track(|| {
                if default {
                    (!conditions.is_empty()).then(|| format!("NOT ({})", conditions.join(" OR ")))
                } else if g.2.is_empty() {
                    None
                } else {
                    Some(condition(&g.2, &g.0))
                }
            });
            let mut ports = Vec::new();
            for (i, p) in members.iter().enumerate() {
                let (source, mut used, mut filters, mark) =
                    scope.track(|| inputs.get(i).and_then(|input| scope.resolve(&input.name)));
                merge(&mut used, cused.iter().copied());
                merge(&mut used, gused.iter().copied());
                merge(&mut filters, cfilters.iter().cloned());
                merge(&mut filters, gfilters.iter().cloned());
                if let Some(f) = &filter {
                    merge(&mut filters, [Cond::Filter(f.clone())]);
                }
                ports.push((
                    p.name.clone(),
                    Ref {
                        ctes: used,
                        sql: source.unwrap_or_else(|| "NULL".into()),
                        mark,
                        filters,
                    },
                ));
            }
            self.register_refs(&node.name, ports);
        }
        self.drain(scope);
    }

    fn union(&mut self, node: &Node, trans: &Trans) {
        let out_group = trans
            .groups
            .iter()
            .find(|g| g.1.starts_with("OUTPUT"))
            .map(|g| g.0.clone());
        let Some(out_group) = out_group else {
            self.warn(format!(
                "union `{}` lists no output group and is not read",
                trans.name
            ));
            return;
        };
        let outputs: Vec<&Port> = trans
            .ports
            .iter()
            .filter(|p| p.group.eq_ignore_ascii_case(&out_group))
            .collect();
        let inputs = self.inputs_of(&node.name);
        let mut branches = Vec::new();
        let mut deps = Vec::new();
        for g in trans.groups.iter().filter(|g| g.1 == "INPUT") {
            let members: Vec<&Port> = trans
                .ports
                .iter()
                .filter(|p| p.group.eq_ignore_ascii_case(&g.0))
                .collect();
            let mut items = Vec::new();
            let mut used = Vec::new();
            let mut filters = Vec::new();
            for (i, out) in outputs.iter().enumerate() {
                let r = members
                    .get(i)
                    .and_then(|m| inputs.get(&m.name.to_ascii_lowercase()));
                if let Some(r) = r {
                    merge(&mut used, r.ctes.iter().copied());
                    merge(&mut filters, r.filters.iter().cloned());
                }
                items.push(format!(
                    "{} AS {}",
                    r.map_or("NULL", |r| r.sql.as_str()),
                    self.id(&out.name)
                ));
            }
            deps.extend(
                used.iter()
                    .copied()
                    .filter(|c| !deps.contains(c))
                    .collect::<Vec<_>>(),
            );
            branches.push(format!(
                "SELECT {}{}",
                items.join(", "),
                self.tables_where(&used, &filters)
            ));
        }
        if branches.is_empty() {
            return;
        }
        let cte = self.add(&node.name, None, branches.join(" UNION ALL "), deps);
        let ports: Vec<(String, usize)> = outputs.iter().map(|p| (p.name.clone(), cte)).collect();
        self.register(&node.name, &ports, Vec::new());
    }

    fn normalizer(&mut self, node: &Node, trans: &Trans, scope: &Scope, outputs: &[&Port]) {
        // The designer names the occurrences of a multiple-occurring input `<COLUMN>_in1`, `_in2`.
        let stem = |name: &str| {
            let lower = name.to_ascii_lowercase();
            let digits = lower.trim_end_matches(|c: char| c.is_ascii_digit());
            digits.strip_suffix("_in").unwrap_or(digits).to_string()
        };
        let inputs: Vec<&Port> = trans.ports.iter().filter(|p| p.has("INPUT")).collect();
        let items: Vec<String> = outputs
            .iter()
            .map(|p| {
                let same: Vec<String> = inputs
                    .iter()
                    .filter(|i| {
                        i.name.eq_ignore_ascii_case(&p.name) || stem(&i.name) == stem(&p.name)
                    })
                    .filter_map(|i| scope.resolve(&i.name))
                    .collect();
                let value = match same.len() {
                    0 => {
                        let name = p.name.to_ascii_uppercase();
                        if !(name.starts_with("GK_") || name.starts_with("GCID_")) {
                            self.warn(format!(
                                "transformation {}: the output `{}` finds no input of its name, so its value is not traced",
                                node.name, p.name
                            ));
                        }
                        "NORMALIZER_GENERATED()".to_string()
                    }
                    1 => same[0].clone(),
                    _ => format!("NORMALIZE({})", same.join(", ")),
                };
                format!("{value} AS {}", self.id(&p.name))
            })
            .collect();
        let used = scope.used.borrow().clone();
        let from = self.tables_where(&used, &scope.filters.borrow());
        let cte = self.add(
            &node.name,
            None,
            format!("SELECT {}{from}", items.join(", ")),
            used,
        );
        let ports: Vec<(String, usize)> = outputs.iter().map(|p| (p.name.clone(), cte)).collect();
        let marks = outputs
            .iter()
            .map(|p| (cte, p.name.clone(), "normalized"))
            .collect();
        self.register(&node.name, &ports, marks);
        self.drain(scope);
    }

    fn opaque(&mut self, node: &Node, trans: &Trans, scope: &Scope, outputs: &[&Port]) {
        let inputs: Vec<&Port> = trans.ports.iter().filter(|p| p.has("INPUT")).collect();
        let args: Vec<String> = inputs
            .iter()
            .filter_map(|p| scope.resolve(&p.name))
            .take(256)
            .collect();
        let label: String = trans
            .ttype
            .to_ascii_uppercase()
            .chars()
            .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
            .collect();
        let items: Vec<String> = outputs
            .iter()
            .map(|p| {
                let pass = inputs
                    .iter()
                    .find(|i| i.name.eq_ignore_ascii_case(&p.name))
                    .and_then(|i| scope.resolve(&i.name));
                format!(
                    "{} AS {}",
                    pass.unwrap_or_else(|| format!("INFA_OPAQUE_{label}({})", args.join(", "))),
                    self.id(&p.name)
                )
            })
            .collect();
        let used = scope.used.borrow().clone();
        let from = self.tables_where(&used, &scope.filters.borrow());
        let cte = self.add(
            &node.name,
            None,
            format!("SELECT {}{from}", items.join(", ")),
            used,
        );
        let ports: Vec<(String, usize)> = outputs.iter().map(|p| (p.name.clone(), cte)).collect();
        self.register(&node.name, &ports, Vec::new());
        self.warn(format!(
            "transformation `{}` ({}) is not read, so its output is opaque: ports it does not pass through are computed from all its inputs",
            trans.name, trans.ttype
        ));
        self.drain(scope);
    }

    fn target(&mut self, node: &Node) {
        let Some(def) = self.folder.targets.get(&node.definition) else {
            return;
        };
        let mut items = Vec::new();
        let mut used = Vec::new();
        let mut marks = Vec::new();
        let mut filters: Vec<Cond> = Vec::new();
        for field in &def.fields {
            let Some((from, from_field)) = self
                .by_target
                .get(&(node.name.clone(), field.to_ascii_lowercase()))
            else {
                continue;
            };
            let Some(r) = self.upstream(from, from_field) else {
                continue;
            };
            merge(&mut used, r.ctes.iter().copied());
            merge(&mut filters, r.filters.iter().cloned());
            if let Some(m) = r.mark {
                marks.push((field.clone(), m.to_string()));
            }
            items.push(format!("{} AS {}", r.sql, self.id(field)));
        }
        if items.is_empty() {
            return;
        }
        let target = definition_table(def, &node.definition, self.shared.quote);
        let select = format!(
            "SELECT {}{}",
            items.join(", "),
            self.tables_where(&used, &filters)
        );
        let sql = format!(
            "CREATE TABLE {target} AS WITH {} {select}",
            self.render(&used, &select)
        );
        self.sql_bytes += sql.len();
        if self.sql_bytes > MAX_SQL {
            self.over = true;
            return;
        }
        self.statements.push(Statement {
            target: if def.table.is_empty() {
                node.definition.clone()
            } else {
                def.table.clone()
            },
            sql,
            marks,
        });
    }
}

/// The statements of one mapping.
pub fn compile(folder: &Folder, m: &Mapping) -> MappingOut {
    let (mut nodes, mut conns, mut warnings) = (Vec::new(), Vec::new(), Vec::new());
    flatten(folder, m, "", 0, &mut nodes, &mut conns, &mut warnings);
    let dialect = nodes
        .iter()
        .find_map(|n| {
            folder
                .sources
                .get(&n.definition)
                .filter(|_| n.trans.is_none())
                .map(|d| d.database_type.clone())
        })
        .and_then(|t| dialect_of(&t))
        .map(str::to_string);
    let quote = sql::quote_style(dialect.as_deref());
    let lookups: HashMap<String, &Trans> = nodes
        .iter()
        .filter_map(|n| {
            n.trans
                .as_ref()
                .filter(|t| t.ttype == "lookup procedure")
                .map(|t| (n.name.to_ascii_lowercase(), t))
        })
        .chain(nodes.iter().filter_map(|n| {
            n.trans
                .as_ref()
                .filter(|t| t.ttype == "lookup procedure")
                .map(|t| (t.name.to_ascii_lowercase(), t))
        }))
        .collect();
    let mut overrides: Vec<String> = lookups
        .values()
        .filter_map(|t| lookup_source(t, quote))
        .filter(|s| s.starts_with('('))
        .collect();
    overrides.sort();
    overrides.dedup();
    let sources: HashMap<String, String> = overrides
        .iter()
        .enumerate()
        .map(|(i, text)| (text.clone(), format!("i_lookup_source_{i}")))
        .collect();
    let shared = Shared {
        quote,
        lookups,
        sources,
    };
    let node_index: HashMap<&str, usize> = nodes
        .iter()
        .enumerate()
        .map(|(i, n)| (n.name.as_str(), i))
        .collect();
    let mut by_target = HashMap::new();
    for c in &conns {
        by_target
            .entry((c.to.clone(), c.to_field.to_ascii_lowercase()))
            .or_insert((c.from.clone(), c.from_field.clone()));
    }
    let mut inbound: HashMap<String, Vec<Feed>> = HashMap::new();
    for ((to, field), from) in &by_target {
        inbound
            .entry(to.clone())
            .or_default()
            .push((field.clone(), from.clone()));
    }
    let mut compiler = Compiler {
        folder,
        shared: &shared,
        nodes: &nodes,
        node_index,
        inbound,
        by_target,
        sql_bytes: 0,
        over: false,
        ctes: overrides
            .iter()
            .map(|text| Cte {
                name: shared.sources[text].clone(),
                columns: None,
                body: text[1..text.len() - 1].to_string(),
                deps: Vec::new(),
            })
            .collect(),
        fields: HashMap::new(),
        warnings,
        statements: Vec::new(),
    };
    // Kahn's algorithm, so no recursion follows a chain of instances however long.
    let mut waiting = vec![0usize; nodes.len()];
    let mut after: Vec<Vec<usize>> = vec![Vec::new(); nodes.len()];
    for c in &conns {
        if let (Some(&from), Some(&to)) = (
            compiler.node_index.get(c.from.as_str()),
            compiler.node_index.get(c.to.as_str()),
        ) {
            waiting[to] += 1;
            after[from].push(to);
        }
    }
    let mut ready: Vec<usize> = (0..nodes.len()).filter(|&i| waiting[i] == 0).collect();
    ready.reverse();
    let mut order = Vec::new();
    while let Some(at) = ready.pop() {
        order.push(at);
        for &next in &after[at] {
            waiting[next] -= 1;
            if waiting[next] == 0 {
                ready.push(next);
            }
        }
    }
    if order.len() < nodes.len() {
        compiler.warn(format!(
            "{} instances are in a loop of connectors and are not read",
            nodes.len() - order.len()
        ));
    }
    for &i in &order {
        if compiler.over {
            break;
        }
        compiler.compile_node(i);
    }
    for &i in &order {
        if compiler.over {
            break;
        }
        if compiler.nodes[i].ttype == "target definition" {
            compiler.target(&compiler.nodes[i]);
        }
    }
    if compiler.over {
        compiler.warnings.push(format!(
            "the mapping makes more than {} MiB of SQL; what is past that is not read",
            MAX_SQL >> 20
        ));
    }
    MappingOut {
        name: m.name.clone(),
        description: m.description.clone(),
        dialect,
        statements: compiler.statements,
        warnings: compiler.warnings,
    }
}

//! A Data Flow task: components joined by paths, every column named by a lineage id.

use std::cell::Cell;
use std::collections::{HashMap, HashSet, VecDeque};
use std::rc::Rc;

use roxmltree::Node;

use super::expr::{self, Names};
use super::{Package, attr, child, elements};
use crate::plan::val::{Refs, Val, finish_flow};
use crate::plan::{SqlText, Table, Task, name_parts};

/// How many components a data flow is read for.
const MAX_COMPONENTS: usize = 50_000;
/// How much a data flow may cost to follow, in characters of formula and entries of what decides
/// rows, before the rest is left unread.
const MAX_WORK: usize = 64 << 20;

#[derive(Debug, Default)]
struct Col {
    ref_id: String,
    lineage: String,
    name: String,
    cached: String,
    external: Option<String>,
    props: HashMap<String, String>,
    data_type: String,
    length: String,
    precision: String,
    scale: String,
}

#[derive(Debug, Default)]
struct Port {
    ref_id: String,
    name: String,
    error: bool,
    columns: Vec<Col>,
    external: HashMap<String, String>,
    props: HashMap<String, String>,
}

#[derive(Debug, Default)]
struct Comp {
    name: String,
    class: String,
    props: HashMap<String, String>,
    connection: Option<String>,
    inputs: Vec<Port>,
    outputs: Vec<Port>,
}

fn props_of(node: Node<'_, '_>) -> HashMap<String, String> {
    let mut out = HashMap::new();
    if let Some(list) = child(node, "properties") {
        for p in elements(list, "property") {
            if let Some(name) = attr(p, "name") {
                out.insert(name.to_string(), p.text().unwrap_or("").to_string());
            }
        }
    }
    out
}

fn column(node: Node<'_, '_>, input: bool) -> Col {
    let ref_id = attr(node, "refId").unwrap_or("");
    let lineage = attr(node, "lineageId").unwrap_or(ref_id).to_string();
    let name = attr(node, "name")
        .or_else(|| attr(node, "cachedName"))
        .unwrap_or("")
        .to_string();
    Col {
        ref_id: ref_id.to_string(),
        lineage,
        cached: attr(node, "cachedName").map_or_else(|| name.clone(), str::to_string),
        name,
        external: attr(node, "externalMetadataColumnId").map(str::to_string),
        props: props_of(node),
        data_type: attr(node, if input { "cachedDataType" } else { "dataType" })
            .unwrap_or("")
            .to_string(),
        length: attr(node, if input { "cachedLength" } else { "length" })
            .unwrap_or("")
            .to_string(),
        precision: attr(
            node,
            if input {
                "cachedPrecision"
            } else {
                "precision"
            },
        )
        .unwrap_or("")
        .to_string(),
        scale: attr(node, if input { "cachedScale" } else { "scale" })
            .unwrap_or("")
            .to_string(),
    }
}

fn port(node: Node<'_, '_>, input: bool) -> Port {
    let mut out = Port {
        ref_id: attr(node, "refId").unwrap_or("").to_string(),
        name: attr(node, "name").unwrap_or("").to_string(),
        error: attr(node, "isErrorOut") == Some("true"),
        props: props_of(node),
        ..Port::default()
    };
    if let Some(list) = child(
        node,
        if input {
            "inputColumns"
        } else {
            "outputColumns"
        },
    ) {
        let tag = if input { "inputColumn" } else { "outputColumn" };
        out.columns = elements(list, tag).map(|c| column(c, input)).collect();
    }
    if let Some(list) = child(node, "externalMetadataColumns") {
        for e in elements(list, "externalMetadataColumn") {
            if let (Some(r), Some(n)) = (attr(e, "refId"), attr(e, "name")) {
                out.external.insert(r.to_string(), n.to_string());
            }
        }
    }
    out
}

fn component(node: Node<'_, '_>) -> Comp {
    let mut comp = Comp {
        name: attr(node, "name").unwrap_or("").to_string(),
        class: attr(node, "componentClassID").unwrap_or("").to_string(),
        props: props_of(node),
        ..Comp::default()
    };
    if let Some(list) = child(node, "connections") {
        comp.connection = elements(list, "connection")
            .find_map(|c| {
                attr(c, "connectionManagerRefId").or_else(|| attr(c, "connectionManagerID"))
            })
            .map(str::to_string);
    }
    if let Some(list) = child(node, "inputs") {
        comp.inputs = elements(list, "input").map(|n| port(n, true)).collect();
    }
    if let Some(list) = child(node, "outputs") {
        comp.outputs = elements(list, "output").map(|n| port(n, false)).collect();
    }
    comp
}

#[derive(PartialEq)]
enum Kind {
    Source,
    Destination,
    Command,
    Script,
    Derived,
    Convert,
    CharMap,
    CopyMap,
    Lookup,
    MergeJoin,
    Union,
    Aggregate,
    Split,
    /// A component that only passes its columns on, as a Sort or a Multicast does.
    Pass,
    /// A component with no rule here.
    Unknown,
}

fn kind(comp: &Comp) -> Kind {
    let id = comp.class.to_ascii_lowercase();
    let class = format!(
        "{id} {}",
        comp.props
            .get("UserComponentTypeName")
            .map_or("", String::as_str)
            .to_ascii_lowercase()
    );
    let has = |w: &str| class.contains(w);
    if has("script") {
        Kind::Script
    } else if has("oledbcommand") {
        Kind::Command
    } else if has("destination") || id.ends_with("dst") || id.ends_with("dest") {
        Kind::Destination
    } else if has("source") || id.ends_with("src") || has("datareader") {
        Kind::Source
    } else if has("derivedcolumn") {
        Kind::Derived
    } else if has("dataconvert") {
        Kind::Convert
    } else if has("charactermap") {
        Kind::CharMap
    } else if has("copymap") {
        Kind::CopyMap
    } else if has("lookup") && !has("fuzzy") && !has("term") {
        Kind::Lookup
    } else if has("mergejoin") {
        Kind::MergeJoin
    } else if has("unionall") || has("merge") {
        Kind::Union
    } else if has("aggregate") {
        Kind::Aggregate
    } else if has("conditionalsplit") {
        Kind::Split
    } else if has("sort") || has("multicast") || has("rowcount") || has("sampling") {
        Kind::Pass
    } else {
        Kind::Unknown
    }
}

fn sql_type(c: &Col) -> Option<String> {
    let n = |s: &str| s.parse::<u32>().ok().filter(|&v| v > 0);
    Some(match c.data_type.as_str() {
        "wstr" | "str" => n(&c.length).map_or("VARCHAR".to_string(), |l| format!("VARCHAR({l})")),
        "i1" | "ui1" => "TINYINT".to_string(),
        "i2" | "ui2" => "SMALLINT".to_string(),
        "i4" | "ui4" => "INT".to_string(),
        "i8" | "ui8" => "BIGINT".to_string(),
        "r4" => "FLOAT".to_string(),
        "r8" => "DOUBLE".to_string(),
        "cy" => "DECIMAL(19, 4)".to_string(),
        "numeric" | "decimal" => match (n(&c.precision), c.scale.parse::<u32>().ok()) {
            (Some(p), Some(s)) => format!("DECIMAL({p}, {s})"),
            _ => "DECIMAL".to_string(),
        },
        "bool" => "BOOLEAN".to_string(),
        "dbdate" | "date" => "DATE".to_string(),
        "dbtimestamp" | "dbtimestamp2" => "TIMESTAMP".to_string(),
        _ => return None,
    })
}

/// The table parts a name such as `[dbo].[orders]` is, behind a database if one is known.
fn parts(database: Option<String>, name: &str) -> Vec<String> {
    let mut out: Vec<String> = database.into_iter().collect();
    out.extend(name_parts(name));
    out
}

/// Whether a variable's text is a plain number, so it is one in SQL.
fn is_number(text: &str) -> bool {
    !text.is_empty()
        && text
            .chars()
            .all(|c| c.is_ascii_digit() || "+-.eE".contains(c))
        && text.parse::<f64>().is_ok()
}

/// The lineage ids a `#{...}` expression or a bare id names.
fn ids_in(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest = text;
    while let Some(start) = rest.find("#{") {
        let after = &rest[start + 2..];
        match after.find('}') {
            Some(end) => {
                out.push(after[..end].to_string());
                rest = &after[end + 1..];
            }
            None => break,
        }
    }
    if out.is_empty() && !text.trim().is_empty() && text.trim() != "0" {
        out.push(text.trim().to_string());
    }
    out
}

/// The properties of components that expressions of the data flow task set at run time.
#[derive(Default)]
pub struct Overrides {
    /// `(component, property)` pairs.
    props: HashSet<(String, String)>,
    /// Components some other part of which an expression sets (a column's expression, say).
    tainted: HashSet<String>,
}

/// The property expressions of a Data Flow task that name a component: `[Comp].[Prop]`.
pub fn overrides(node: Node<'_, '_>) -> Overrides {
    let mut out = Overrides::default();
    for expression in elements(node, "PropertyExpression") {
        let Some(name) = attr(expression, "Name").map(str::trim) else {
            continue;
        };
        let Some(rest) = name.strip_prefix('[') else {
            continue;
        };
        let Some((comp, after)) = rest.split_once(']') else {
            continue;
        };
        let simple = after
            .strip_prefix(".[")
            .and_then(|a| a.strip_suffix(']'))
            .filter(|a| !a.contains('['));
        match simple {
            Some(prop) => {
                out.props.insert((comp.to_string(), prop.to_string()));
            }
            None => {
                out.tainted.insert(comp.to_string());
            }
        }
    }
    out
}

/// Where a component reads or writes.
enum Target {
    Relational(Option<String>),
    File(String),
    Unusable(String),
}

struct Flow<'a> {
    pkg: &'a Package<'a>,
    task: &'a str,
    refs: Refs,
    tables: Vec<Table>,
    vals: HashMap<String, Val>,
    warnings: Vec<String>,
    said: HashSet<String>,
    sql: Vec<SqlText>,
    over: Overrides,
    work: usize,
    /// The bytes of formula copied out of `vals`, charged with the work at the next `charge`.
    copied: Cell<usize>,
    capped: bool,
    /// The columns a component replaced, as the components after it see them: a column keeps its
    /// lineage id when a component replaces it, so a branch that does not pass through the
    /// component still has the column it was.
    scope: Rc<Scoped>,
    pending: HashMap<String, Val>,
    visible: Vec<Rc<Scoped>>,
    /// An input's reference id to the components wired to it.
    feeds: HashMap<String, Vec<usize>>,
    /// What each replaced column was replaced by anywhere, for an input no path is wired to.
    replaced: HashMap<String, Vec<usize>>,
}

type Scoped = HashMap<String, Val>;

fn weight(v: &Val) -> usize {
    v.text.as_ref().map_or(0, String::len) + v.reads.len() * 8 + 48
}

struct Scope<'s, 'a> {
    flow: &'s mut Flow<'a>,
    /// Names of the component's input columns, for the friendly form.
    by_name: &'s HashMap<String, String>,
}

impl Names for Scope<'_, '_> {
    fn lineage(&mut self, id: &str) -> Val {
        self.flow.val(id)
    }
    fn column(&mut self, name: &str) -> Val {
        match self.by_name.get(name) {
            Some(id) => self.flow.val(id),
            None => Val::unknown(Vec::new()),
        }
    }
    fn variable(&mut self, name: &str) -> Val {
        let key = name.trim_start_matches('$');
        match self.flow.pkg.literal(key) {
            Some(v) => {
                if is_number(v) {
                    Val::literal(v, false)
                } else {
                    Val::string(v)
                }
            }
            None => Val::call("PARAM", &[Val::string(name)]),
        }
    }
}

impl<'a> Flow<'a> {
    fn say(&mut self, text: String) {
        if self.said.insert(text.clone()) {
            self.warnings.push(text);
        }
    }

    /// Charges `amount` of work; once the data flow has cost too much the rest is left unread.
    fn charge(&mut self, amount: usize) {
        self.work = self
            .work
            .saturating_add(amount)
            .saturating_add(self.copied.take());
        if self.work > MAX_WORK && !self.capped {
            self.capped = true;
            self.say(
                "the data flow is too much to follow, so the rest of it is not read".to_string(),
            );
        }
    }

    fn put(&mut self, lineage: &str, val: Val) {
        self.charge(val.text.as_ref().map_or(0, String::len) + val.reads.len() * 8 + 16);
        let val = if self.capped {
            Val::unknown(Vec::new())
        } else {
            val
        };
        self.vals.insert(lineage.to_string(), val);
    }

    fn table_index(&mut self, table: Table) -> usize {
        match self.tables.iter().position(|t| *t == table) {
            Some(at) => at,
            None => {
                self.tables.push(table);
                self.tables.len() - 1
            }
        }
    }

    fn val(&self, lineage: &str) -> Val {
        match self.scope.get(lineage).or_else(|| self.vals.get(lineage)) {
            Some(v) => {
                self.copied.set(self.copied.get().saturating_add(weight(v)));
                v.clone()
            }
            None => Val::unknown(Vec::new()),
        }
    }

    /// The value of a column of an input: as the components wired to the input leave it. An input
    /// no path reaches may have it as any of them do, so a column replaced anywhere is unknown.
    fn val_in(&self, lineage: &str, wired: bool) -> Val {
        if !wired && let Some(reads) = self.replaced.get(lineage) {
            let mut all = self
                .vals
                .get(lineage)
                .map_or(Vec::new(), |v| v.reads.clone());
            all.extend(reads.iter().copied());
            all.sort_unstable();
            all.dedup();
            return Val::unknown(all);
        }
        self.val(lineage)
    }

    /// Makes the scope of an input the one the components wired to it leave; the scope before.
    fn enter(&mut self, port: &Port) -> Rc<Scoped> {
        let before = Rc::clone(&self.scope);
        if let Some(ups) = self.feeds.get(&port.ref_id) {
            let maps: Vec<Rc<Scoped>> = ups.iter().map(|&u| Rc::clone(&self.visible[u])).collect();
            self.scope = self.merge(maps);
        }
        before
    }

    fn merge(&mut self, maps: Vec<Rc<Scoped>>) -> Rc<Scoped> {
        let mut maps = maps;
        maps.dedup_by(|a, b| Rc::ptr_eq(a, b));
        match maps.len() {
            0 => Rc::new(Scoped::new()),
            1 => maps.remove(0),
            _ => {
                let mut all = Scoped::new();
                for m in &maps {
                    for (k, v) in m.iter() {
                        all.entry(k.clone()).or_insert_with(|| v.clone());
                    }
                }
                self.charge(all.values().map(weight).sum());
                Rc::new(all)
            }
        }
    }

    /// A column the component replaces: the components after it see the new value under the
    /// lineage id, and no others do.
    fn replace(&mut self, lineage: &str, val: Val) {
        self.charge(weight(&val));
        self.replaced
            .entry(lineage.to_string())
            .or_default()
            .extend(val.reads.iter().copied());
        self.pending.insert(lineage.to_string(), val);
    }

    /// A property of a component, unless an expression of the data flow task sets it.
    fn prop(&mut self, comp: &Comp, key: &str) -> Option<String> {
        if self
            .over
            .props
            .contains(&(comp.name.clone(), key.to_string()))
        {
            self.say(format!(
                "{}: {key} is set by a property expression, so it is not read",
                comp.name
            ));
            return None;
        }
        comp.props
            .get(key)
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
    }

    fn target(&self, comp: &Comp) -> Target {
        let Some(id) = comp.connection.as_deref() else {
            return Target::Relational(None);
        };
        let Some(conn) = self.pkg.conn(id) else {
            return Target::Relational(None);
        };
        if conn.by_expression {
            Target::Unusable(format!(
                "its connection {} is set by an expression, so where it goes is not read",
                conn.name
            ))
        } else if conn.is_file() {
            Target::File(conn.connection_string.clone())
        } else if conn.is_relational() {
            Target::Relational(conn.database())
        } else {
            Target::Unusable(format!(
                "its connection {} is a {} connection, which is not read as a table",
                conn.name, conn.kind
            ))
        }
    }

    fn translate(
        &mut self,
        comp: &Comp,
        by_name: &HashMap<String, String>,
        text: &str,
        context: &str,
    ) -> Val {
        let mut scope = Scope {
            flow: self,
            by_name,
        };
        match expr::translate(text, &mut scope) {
            Ok(v) => v,
            Err(why) => {
                let reads: Vec<usize> = if text.contains("#{") {
                    ids_in(text)
                        .iter()
                        .flat_map(|id| self.val(id).reads)
                        .collect()
                } else {
                    Vec::new()
                };
                self.say(format!(
                    "{}: {context}: the expression `{}` is not read: {why}",
                    comp.name,
                    brief(text)
                ));
                Val::unknown(reads)
            }
        }
    }

    /// The table a source or a lookup reads, from its properties and connection.
    fn table_of(&mut self, comp: &Comp, mode: &str) -> Option<usize> {
        let db = match self.target(comp) {
            Target::Relational(db) => db,
            Target::File(path) => {
                return Some(self.table_index(Table::file(vec![
                    "files".to_string(),
                    String::new(),
                    path,
                ])));
            }
            Target::Unusable(why) => {
                self.say(format!("{}: {why}", comp.name));
                return None;
            }
        };
        let odbc = comp.class.to_ascii_lowercase().contains("odbc");
        let mode = match (odbc, mode) {
            // The ODBC source numbers its modes 0 for a table and 1 for a command.
            (true, "1") => "2",
            (_, m) => m,
        };
        let variable = |this: &mut Self, key: &str| {
            let name = this.prop(comp, key)?;
            let literal = this.pkg.literal(&name).map(str::to_string);
            if literal.is_none() {
                this.say(format!(
                    "{}: the variable {name} that names what it reads holds no literal",
                    comp.name
                ));
            }
            literal
        };
        let named = |this: &mut Self| {
            this.prop(comp, "OpenRowset")
                .or_else(|| this.prop(comp, "TableOrViewName"))
                .or_else(|| this.prop(comp, "TableName"))
        };
        let (table, command) = match mode {
            "0" => (named(self), None),
            "1" => (variable(self, "OpenRowsetVariable"), None),
            "2" => (None, self.prop(comp, "SqlCommand")),
            "3" => (None, variable(self, "SqlCommandVariable")),
            _ => (named(self), self.prop(comp, "SqlCommand")),
        };
        if let Some(t) = table {
            return Some(self.table_index(Table::relation(parts(db, &t), Some("tsql"))));
        }
        let command = command?;
        // `select * from [dbo].[x]` is the table.
        let lower = command.trim().trim_end_matches(';').trim();
        if let Some(rest) = lower.to_ascii_lowercase().strip_prefix("select * from ")
            && !rest.contains(char::is_whitespace)
        {
            let name = &lower[lower.len() - rest.len()..];
            return Some(self.table_index(Table::relation(parts(db, name), Some("tsql"))));
        }
        let id = format!("{}.{}.{}", self.pkg.name, self.task, comp.name);
        let on = db.unwrap_or_default();
        Some(
            self.table_index(
                Table::query(id, super::without_markers(&command), Some("tsql")).on(&on),
            ),
        )
    }

    /// The table a destination writes.
    fn destination(&mut self, comp: &Comp) -> Result<Table, String> {
        let db = match self.target(comp) {
            Target::Relational(db) => db,
            Target::File(path) => {
                return Ok(Table::file(vec!["files".to_string(), String::new(), path]));
            }
            Target::Unusable(why) => return Err(why),
        };
        let by_variable = if self
            .over
            .props
            .contains(&(comp.name.clone(), "AccessMode".to_string()))
        {
            return Err("its access mode is set by a property expression".to_string());
        } else {
            matches!(
                comp.props.get("AccessMode").map(|m| m.trim()),
                Some("1" | "4")
            )
        };
        let name = if by_variable {
            let variable = self.prop(comp, "OpenRowsetVariable");
            match variable.as_deref().and_then(|v| self.pkg.literal(v)) {
                Some(v) => v.to_string(),
                None => {
                    return Err(format!(
                        "its destination table is the variable {}, which holds no literal",
                        variable.as_deref().unwrap_or("it names")
                    ));
                }
            }
        } else {
            let mut found = None;
            for key in [
                "OpenRowset",
                "TableOrViewName",
                "TableName",
                "BulkInsertTableName",
            ] {
                found = self.prop(comp, key);
                if found.is_some() {
                    break;
                }
            }
            found.ok_or_else(|| "its destination table is not a literal".to_string())?
        };
        let parts = parts(db, &name);
        if parts.is_empty() {
            return Err("its destination table is not a literal".to_string());
        }
        Ok(Table::relation(parts, Some("tsql")))
    }

    /// The input columns of a component, by the name they are shown under.
    fn names_of(comp: &Comp) -> HashMap<String, String> {
        comp.inputs
            .iter()
            .flat_map(|i| i.columns.iter())
            .map(|c| (c.cached.clone(), c.lineage.clone()))
            .collect()
    }

    /// An input column's reference id to its lineage id, for properties that name a column by it.
    fn by_reference(comp: &Comp) -> HashMap<&str, &str> {
        comp.inputs
            .iter()
            .flat_map(|i| i.columns.iter())
            .map(|c| (c.ref_id.as_str(), c.lineage.as_str()))
            .collect()
    }

    fn reads_of_inputs(&self, comp: &Comp) -> Vec<usize> {
        let mut seen = HashSet::new();
        comp.inputs
            .iter()
            .flat_map(|i| i.columns.iter())
            .flat_map(|c| self.val(&c.lineage).reads)
            .filter(|r| seen.insert(*r))
            .collect()
    }
}

fn brief(text: &str) -> String {
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() > 60 {
        format!("{}...", flat.chars().take(60).collect::<String>())
    } else {
        flat
    }
}

pub fn read(pkg: &Package<'_>, task: &mut Task, pipeline: Node<'_, '_>, over: Overrides) {
    let comps: Vec<Comp> = child(pipeline, "components")
        .map(|list| {
            elements(list, "component")
                .take(MAX_COMPONENTS + 1)
                .map(component)
                .collect()
        })
        .unwrap_or_default();
    if comps.len() > MAX_COMPONENTS {
        task.warnings.push(format!(
            "more than {MAX_COMPONENTS} components, the data flow is not read"
        ));
        return;
    }
    // Each input's upstream components, from the paths.
    let mut owner_of_output: HashMap<&str, usize> = HashMap::new();
    let mut owner_of_input: HashMap<&str, usize> = HashMap::new();
    for (i, c) in comps.iter().enumerate() {
        c.outputs.iter().for_each(|o| {
            owner_of_output.insert(&o.ref_id, i);
        });
        c.inputs.iter().for_each(|n| {
            owner_of_input.insert(&n.ref_id, i);
        });
    }
    let mut upstream: Vec<Vec<usize>> = vec![Vec::new(); comps.len()];
    let mut downstream: Vec<Vec<usize>> = vec![Vec::new(); comps.len()];
    let mut feeds: HashMap<String, Vec<usize>> = HashMap::new();
    if let Some(paths) = child(pipeline, "paths") {
        for p in elements(paths, "path") {
            if let (Some(start), Some(end)) = (attr(p, "startId"), attr(p, "endId"))
                && let (Some(&from), Some(&to)) =
                    (owner_of_output.get(start), owner_of_input.get(end))
            {
                upstream[to].push(from);
                downstream[from].push(to);
                feeds.entry(end.to_string()).or_default().push(from);
            }
        }
    }
    // Components after what they read (Kahn's algorithm); a cycle is read in the order written.
    let mut waiting: Vec<usize> = upstream.iter().map(Vec::len).collect();
    let mut ready: VecDeque<usize> = (0..comps.len()).filter(|&i| waiting[i] == 0).collect();
    let mut order: Vec<usize> = Vec::with_capacity(comps.len());
    let mut placed = vec![false; comps.len()];
    while let Some(i) = ready.pop_front() {
        placed[i] = true;
        order.push(i);
        for &d in &downstream[i] {
            waiting[d] -= 1;
            if waiting[d] == 0 {
                ready.push_back(d);
            }
        }
    }
    order.extend((0..comps.len()).filter(|&i| !placed[i]));
    let task_name = task.name.clone();
    let none: Rc<Scoped> = Rc::new(Scoped::new());
    let mut flow = Flow {
        pkg,
        task: &task_name,
        refs: Refs::default(),
        tables: Vec::new(),
        vals: HashMap::new(),
        warnings: Vec::new(),
        said: HashSet::new(),
        sql: Vec::new(),
        over,
        work: 0,
        copied: Cell::new(0),
        capped: false,
        scope: Rc::clone(&none),
        pending: HashMap::new(),
        visible: vec![none; comps.len()],
        feeds,
        replaced: HashMap::new(),
    };
    let mut decides: Vec<Vec<usize>> = vec![Vec::new(); comps.len()];
    let mut destinations: Vec<usize> = Vec::new();
    // What decides the rows that reach each component, shared along a chain that adds nothing.
    let none: Rc<Vec<usize>> = Rc::new(Vec::new());
    let mut rows: Vec<Rc<Vec<usize>>> = vec![none; comps.len()];
    for &i in &order {
        flow.charge(0);
        if flow.capped {
            break;
        }
        let comp = &comps[i];
        let mut ups: Vec<usize> = upstream[i].clone();
        ups.sort_unstable();
        ups.dedup();
        let maps: Vec<Rc<Scoped>> = ups.iter().map(|&u| Rc::clone(&flow.visible[u])).collect();
        flow.scope = flow.merge(maps);
        flow.pending.clear();
        let kind = if flow.over.tainted.contains(&comp.name) {
            flow.say(format!(
                "{}: a property expression of the data flow sets part of it, so it is not followed",
                comp.name
            ));
            Kind::Unknown
        } else {
            kind(comp)
        };
        match kind {
            Kind::Source => source(&mut flow, comp),
            Kind::Derived => derived(&mut flow, comp),
            Kind::Convert => convert(&mut flow, comp),
            Kind::CharMap => char_map(&mut flow, comp),
            Kind::CopyMap => copy_map(&mut flow, comp),
            Kind::Lookup => decides[i] = lookup(&mut flow, comp),
            Kind::MergeJoin => decides[i] = merge_join(&mut flow, comp),
            Kind::Union => union(&mut flow, comp),
            Kind::Aggregate => decides[i] = aggregate(&mut flow, comp),
            Kind::Split => decides[i] = split(&mut flow, comp),
            Kind::Script => script(&mut flow, comp),
            Kind::Command => command(&mut flow, comp),
            Kind::Pass => pass(&mut flow, comp),
            Kind::Unknown => unknown(&mut flow, comp),
            Kind::Destination => destinations.push(i),
        }
        flow.visible[i] = if flow.pending.is_empty() {
            Rc::clone(&flow.scope)
        } else {
            let mut all: Scoped = (*flow.scope).clone();
            all.extend(flow.pending.drain());
            flow.charge(all.values().map(weight).sum());
            Rc::new(all)
        };
        rows[i] = if ups.len() == 1 && decides[i].is_empty() {
            Rc::clone(&rows[ups[0]])
        } else if ups.is_empty() && decides[i].is_empty() {
            Rc::new(Vec::new())
        } else {
            let mut all: Vec<usize> = ups.iter().flat_map(|&u| rows[u].iter().copied()).collect();
            all.extend(decides[i].iter().copied());
            all.sort_unstable();
            all.dedup();
            flow.charge(all.len());
            Rc::new(all)
        };
    }
    for &i in &destinations {
        if flow.capped {
            break;
        }
        let comp = &comps[i];
        let target = match flow.destination(comp) {
            Ok(t) => t,
            Err(why) => {
                flow.say(format!("{}: {why}", comp.name));
                continue;
            }
        };
        let mut columns: Vec<(String, Val)> = Vec::new();
        for input in comp.inputs.iter().filter(|p| !p.error) {
            let before = flow.enter(input);
            let wired = flow.feeds.contains_key(&input.ref_id);
            for c in &input.columns {
                let name = c
                    .external
                    .as_ref()
                    .and_then(|e| input.external.get(e))
                    .cloned()
                    .unwrap_or_else(|| c.cached.clone());
                columns.push((name, flow.val_in(&c.lineage, wired)));
            }
            flow.scope = before;
        }
        flow.charge(0);
        if flow.capped {
            break;
        }
        let mut built = finish_flow(target, &columns, &rows[i], &flow.refs, &flow.tables);
        for w in std::mem::take(&mut built.warnings) {
            flow.say(format!("{}: {w}", comp.name));
        }
        if !task.flows.contains(&built) {
            task.flows.push(built);
        }
    }
    for w in flow.warnings {
        if !task.warnings.contains(&w) {
            task.warnings.push(w);
        }
    }
    for s in flow.sql {
        if !task.sql.contains(&s) {
            task.sql.push(s);
        }
    }
}

fn source(flow: &mut Flow<'_>, comp: &Comp) {
    let index = if flow
        .over
        .props
        .contains(&(comp.name.clone(), "AccessMode".to_string()))
    {
        flow.say(format!(
            "{}: AccessMode is set by a property expression, so it is not read",
            comp.name
        ));
        None
    } else {
        let mode = comp
            .props
            .get("AccessMode")
            .map_or("", |m| m.trim())
            .to_string();
        flow.table_of(comp, &mode)
    };
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let name = c
                .external
                .as_ref()
                .and_then(|e| output.external.get(e))
                .cloned()
                .unwrap_or_else(|| c.name.clone());
            let val = match index {
                Some(t) => Val::read(
                    flow.refs.intern(t, &name),
                    matches!(c.data_type.as_str(), "wstr" | "str"),
                ),
                None => Val::unknown(Vec::new()),
            };
            flow.put(&c.lineage, val);
        }
    }
    if index.is_none() {
        flow.say(format!(
            "{}: the table or query it reads is not a literal",
            comp.name
        ));
    }
}

fn is_text(c: &Col) -> bool {
    matches!(c.data_type.as_str(), "wstr" | "str")
}

fn expression_of(c: &Col) -> Option<&String> {
    c.props
        .get("Expression")
        .or_else(|| c.props.get("FriendlyExpression"))
        .filter(|t| !t.trim().is_empty())
}

/// Every expression is worked on the columns the component was given, so a column it makes is
/// not one another expression of it reads. A column it replaces keeps its lineage id.
fn derived(flow: &mut Flow<'_>, comp: &Comp) {
    let by_name = Flow::names_of(comp);
    let mut made: Vec<(String, Val)> = Vec::new();
    let mut replaced: Vec<(String, Val)> = Vec::new();
    for input in &comp.inputs {
        for c in &input.columns {
            if let Some(t) = expression_of(c) {
                let val = flow.translate(comp, &by_name, t, &format!("column {}", c.cached));
                replaced.push((c.lineage.clone(), val.with_string(is_text(c))));
            }
        }
    }
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let val = match expression_of(c) {
                Some(t) => flow.translate(comp, &by_name, t, &format!("column {}", c.name)),
                None => Val::unknown(Vec::new()),
            };
            made.push((c.lineage.clone(), val.with_string(is_text(c))));
        }
    }
    for (lineage, val) in replaced {
        flow.replace(&lineage, val);
    }
    for (lineage, val) in made {
        flow.put(&lineage, val);
    }
}

fn convert(flow: &mut Flow<'_>, comp: &Comp) {
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let source = c
                .props
                .get("SourceInputColumnLineageID")
                .map(|t| ids_in(t))
                .and_then(|v| v.into_iter().next());
            let from = source.map_or_else(|| Val::unknown(Vec::new()), |id| flow.val(&id));
            let val = match (sql_type(c), from.wrapped()) {
                (Some(sql), Some(t)) => {
                    Val::combine(Some(format!("CAST({t} AS {sql})")), &[from], true)
                }
                _ => Val::combine(None, &[from], true),
            };
            flow.put(&c.lineage, val);
        }
    }
}

/// What a Character Map does to a value: only changing case is a formula here.
fn mapped(flags: Option<&String>, from: &Val) -> Val {
    let flags = flags.and_then(|f| f.trim().parse::<i64>().ok());
    // 0x1000000 asks for linguistic casing, which is the same call in SQL.
    let function = match flags.map(|f| f & !0x0100_0000) {
        Some(256) => Some("LOWER"),
        Some(512) => Some("UPPER"),
        _ => None,
    };
    match function {
        Some(f) => Val::call(f, std::slice::from_ref(from)).with_string(true),
        None => Val::unknown(from.reads.clone()),
    }
}

fn char_map(flow: &mut Flow<'_>, comp: &Comp) {
    let mut made: Vec<(String, Val)> = Vec::new();
    let mut replaced: Vec<(String, Val)> = Vec::new();
    for input in &comp.inputs {
        for c in &input.columns {
            if c.props.contains_key("MapFlags") {
                replaced.push((
                    c.lineage.clone(),
                    mapped(c.props.get("MapFlags"), &flow.val(&c.lineage)),
                ));
            }
        }
    }
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let from = c
                .props
                .get("InputColumnLineageID")
                .map(|t| ids_in(t))
                .and_then(|v| v.into_iter().next())
                .map(|id| flow.val(&id));
            let val = from.map_or_else(
                || Val::unknown(Vec::new()),
                |from| mapped(c.props.get("MapFlags"), &from),
            );
            made.push((c.lineage.clone(), val));
        }
    }
    for (lineage, val) in replaced {
        flow.replace(&lineage, val);
    }
    for (lineage, val) in made {
        flow.put(&lineage, val);
    }
}

fn copy_map(flow: &mut Flow<'_>, comp: &Comp) {
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let from = c
                .props
                .get("InputColumnLineageID")
                .map(|t| ids_in(t))
                .and_then(|v| v.into_iter().next());
            let val = from.map_or_else(|| Val::unknown(Vec::new()), |id| flow.val(&id));
            flow.put(&c.lineage, val);
        }
    }
}

fn lookup(flow: &mut Flow<'_>, comp: &Comp) -> Vec<usize> {
    let table = flow.table_of(comp, "");
    let mut decides = Vec::new();
    let mut made: Vec<(String, Val)> = Vec::new();
    let mut replaced: Vec<(String, Val)> = Vec::new();
    for input in &comp.inputs {
        for c in &input.columns {
            if let Some(reference) = c.props.get("JoinToReferenceColumn") {
                decides.extend(flow.val(&c.lineage).reads);
                if let Some(t) = table {
                    decides.push(flow.refs.intern(t, reference));
                }
            }
            // A column the lookup replaces with the reference table's.
            if let Some(reference) = c.props.get("CopyFromReferenceColumn") {
                let val = match table {
                    Some(t) => Val::read(flow.refs.intern(t, reference), is_text(c)),
                    None => Val::unknown(flow.val(&c.lineage).reads),
                };
                replaced.push((c.lineage.clone(), val));
            }
        }
    }
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let val = match (c.props.get("CopyFromReferenceColumn"), table) {
                (Some(reference), Some(t)) => Val::read(flow.refs.intern(t, reference), is_text(c)),
                _ => Val::unknown(Vec::new()),
            };
            made.push((c.lineage.clone(), val));
        }
    }
    for (lineage, val) in replaced {
        flow.replace(&lineage, val);
    }
    for (lineage, val) in made {
        flow.put(&lineage, val);
    }
    decides
}

fn merge_join(flow: &mut Flow<'_>, comp: &Comp) -> Vec<usize> {
    let mut decides = Vec::new();
    // Each column of each input, as the components wired to that input leave it, by reference id
    // and by lineage id.
    let mut resolved: HashMap<&str, Val> = HashMap::new();
    for input in &comp.inputs {
        let before = flow.enter(input);
        let wired = flow.feeds.contains_key(&input.ref_id);
        for c in &input.columns {
            let val = flow.val_in(&c.lineage, wired);
            if c.props.get("SortKeyPosition").is_some_and(|p| p != "0") {
                decides.extend(val.reads.iter().copied());
            }
            resolved.insert(c.ref_id.as_str(), val.clone());
            resolved.entry(c.lineage.as_str()).or_insert(val);
        }
        flow.scope = before;
    }
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let from = c
                .props
                .get("InputColumnID")
                .map(|t| ids_in(t))
                .and_then(|v| v.into_iter().next());
            let val = from
                .and_then(|id| resolved.get(id.as_str()).cloned())
                .unwrap_or_else(|| Val::unknown(Vec::new()));
            flow.put(&c.lineage, val);
        }
    }
    decides
}

fn union(flow: &mut Flow<'_>, comp: &Comp) {
    let mut merged: Vec<(String, Vec<Val>)> = Vec::new();
    let mut position: HashMap<String, usize> = HashMap::new();
    let mut feeding = 0;
    for input in &comp.inputs {
        let before = flow.enter(input);
        let wired = flow.feeds.contains_key(&input.ref_id);
        let mut any = false;
        for c in &input.columns {
            let Some(out) = c
                .props
                .get("OutputColumnLineageID")
                .map(|t| ids_in(t))
                .and_then(|v| v.into_iter().next())
            else {
                continue;
            };
            any = true;
            let val = flow.val_in(&c.lineage, wired);
            match position.get(&out) {
                Some(&at) => merged[at].1.push(val),
                None => {
                    position.insert(out.clone(), merged.len());
                    merged.push((out, vec![val]));
                }
            }
        }
        flow.scope = before;
        feeding += usize::from(any);
    }
    for (id, vals) in merged {
        // An input that leaves the column out gives NULL there, which no formula of the others says.
        let same = vals.len() == feeding && vals.iter().all(|v| v.text == vals[0].text);
        let val = if same {
            let mut v = Val::combine(vals[0].text.clone(), &vals, vals[0].atom);
            v.string = vals[0].string;
            v
        } else {
            Val::combine(None, &vals, true)
        };
        flow.put(&id, val);
    }
}

fn aggregate(flow: &mut Flow<'_>, comp: &Comp) -> Vec<usize> {
    let mut decides = Vec::new();
    let by_ref = Flow::by_reference(comp);
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            let kind = c.props.get("AggregationType").map_or("0", String::as_str);
            let input = c
                .props
                .get("AggregationColumnId")
                .map(|t| ids_in(t))
                .and_then(|v| v.into_iter().next());
            let from = input.map(|id| flow.val(by_ref.get(id.as_str()).copied().unwrap_or(&id)));
            // Microsoft's numbering: group by, count, count all, count distinct, sum, average,
            // minimum, maximum.
            let function = match kind {
                "0" => "",
                "1" => "COUNT",
                "2" => "COUNT_ALL",
                "3" => "COUNT_DISTINCT",
                "4" => "SUM",
                "5" => "AVG",
                "6" => "MIN",
                "7" => "MAX",
                _ => "?",
            };
            let val = match (function, from) {
                ("", Some(v)) => {
                    decides.extend(v.reads.iter().copied());
                    v
                }
                ("COUNT_ALL", _) => {
                    let mut v = Val::literal("COUNT(*)", false);
                    v.aggregate = true;
                    v
                }
                ("COUNT_DISTINCT", Some(v)) => {
                    let text = v.wrapped().map(|t| format!("COUNT(DISTINCT {t})"));
                    let mut out = Val::combine(text, &[v], true);
                    out.aggregate = true;
                    out
                }
                (f, Some(v)) if !f.is_empty() && f != "?" && f != "COUNT_ALL" => {
                    let mut out = Val::call(f, &[v]);
                    out.aggregate = true;
                    out
                }
                (_, Some(v)) => Val::unknown(v.reads),
                _ => Val::unknown(Vec::new()),
            };
            flow.put(&c.lineage, val);
        }
    }
    decides
}

fn split(flow: &mut Flow<'_>, comp: &Comp) -> Vec<usize> {
    let by_name = Flow::names_of(comp);
    let mut decides = Vec::new();
    for output in comp.outputs.iter().filter(|o| !o.error) {
        if let Some(text) = output.props.get("Expression") {
            let val = flow.translate(comp, &by_name, text, &format!("output {}", output.name));
            decides.extend(val.reads);
        }
    }
    decides
}

fn script(flow: &mut Flow<'_>, comp: &Comp) {
    let inputs: Vec<&str> = comp
        .inputs
        .iter()
        .flat_map(|i| i.columns.iter())
        .map(|c| c.cached.as_str())
        .collect();
    let outputs: Vec<&str> = comp
        .outputs
        .iter()
        .filter(|o| !o.error)
        .flat_map(|o| o.columns.iter())
        .map(|c| c.name.as_str())
        .collect();
    let reads = flow.reads_of_inputs(comp);
    flow.say(format!(
        "{}: Script Component is not read; reads {} and writes {}",
        comp.name,
        if inputs.is_empty() {
            "no columns".to_string()
        } else {
            inputs.join(", ")
        },
        if outputs.is_empty() {
            "no new columns".to_string()
        } else {
            outputs.join(", ")
        },
    ));
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            flow.put(&c.lineage, Val::unknown(reads.clone()));
        }
    }
}

/// A component this reader has no rule for: its outputs read what it reads and have no formula.
fn unknown(flow: &mut Flow<'_>, comp: &Comp) {
    let reads = flow.reads_of_inputs(comp);
    flow.say(format!(
        "{}: {} is not followed, so its columns have no formula and read every column it reads",
        comp.name,
        if comp.class.is_empty() {
            "the component"
        } else {
            &comp.class
        }
    ));
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            flow.put(&c.lineage, Val::unknown(reads.clone()));
        }
    }
}

/// An OLE DB Command runs its statement for each row: the statement is SQL the task runs.
fn command(flow: &mut Flow<'_>, comp: &Comp) {
    match flow.prop(comp, "SqlCommand") {
        Some(sql) => {
            let text = super::without_markers(&sql);
            let sql = SqlText {
                text,
                dialect: Some("tsql"),
            };
            if !flow.sql.contains(&sql) {
                flow.sql.push(sql);
            }
            flow.say(format!(
                "{}: OLE DB Command runs its statement for each row; the statement is read, its parameters are not tied to columns",
                comp.name
            ));
        }
        None => flow.say(format!(
            "{}: the statement of the OLE DB Command is not a literal",
            comp.name
        )),
    }
    pass(flow, comp);
}

/// A component that passes a column on under the name it had, as a Sort does.
fn pass(flow: &mut Flow<'_>, comp: &Comp) {
    let by_name: HashMap<&str, &str> = comp
        .inputs
        .iter()
        .flat_map(|i| i.columns.iter())
        .map(|c| (c.cached.as_str(), c.lineage.as_str()))
        .collect();
    for output in comp.outputs.iter().filter(|o| !o.error) {
        for c in &output.columns {
            if flow.vals.contains_key(&c.lineage) {
                continue;
            }
            let val = by_name
                .get(c.name.as_str())
                .map_or_else(|| Val::unknown(Vec::new()), |id| flow.val(id));
            flow.put(&c.lineage, val);
        }
    }
}

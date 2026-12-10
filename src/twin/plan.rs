//! The plan of a twin: what each table holds, how each column is drawn, and which parameters
//! (row counts, shifts of means, weights of categories) the calibration may move.
//!
//! The plan is a JSON document the Python side writes from the graph; it is read here with
//! `serde_json::Value`, so the crate takes on no derive machinery, and every mistake in it is a
//! message, never a panic.

use serde_json::Value;

/// How wide a table may be and how long a plan may run: a plan is untrusted input to this reader.
const MAX_TABLES: usize = 10_000;
const MAX_COLUMNS: usize = 4_096;
const MAX_VALUES: usize = 100_000;
const MAX_DAYS: u32 = 365 * 200;

#[derive(Clone, Debug, PartialEq)]
pub struct Plan {
    pub seed: u64,
    /// The first day of the period, in days since 1970-01-01.
    pub start_day: i64,
    pub days: u32,
    /// Relative weight of each weekday, Monday first.
    pub weekly: [f64; 7],
    /// Relative weight of each hour of the day, for timestamps.
    pub hours: [f64; 24],
    pub tables: Vec<Table>,
    pub conserves: Vec<Conserve>,
    pub orders: Vec<Order>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Table {
    pub name: String,
    /// Rows at parameter 1.
    pub rows: u64,
    pub columns: Vec<Column>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Column {
    pub name: String,
    /// Share of rows that are NULL.
    pub nulls: f64,
    pub spec: Spec,
    /// Whether a test or a key makes the values unique.
    pub unique: bool,
}

/// A key's text form: `prefix` and the number zero-padded to `width`.
#[derive(Clone, Debug, PartialEq)]
pub struct KeyText {
    pub prefix: String,
    pub width: usize,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Spec {
    Key {
        start: i64,
        text: Option<KeyText>,
    },
    Foreign {
        table: usize,
        column: usize,
        skew: f64,
        cover: bool,
    },
    Category {
        values: Vec<(String, f64)>,
        tunable: bool,
    },
    Measure(Measure),
    Day {
        monotone: bool,
    },
    Moment {
        monotone: bool,
    },
    Text {
        prefix: String,
        cardinality: u64,
    },
    Flag {
        p_true: f64,
    },
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Shape {
    Uniform { min: f64, max: f64 },
    LogNormal { mean: f64, sigma: f64 },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Number {
    Int,
    Decimal(u8),
    Float,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Measure {
    pub shape: Shape,
    pub number: Number,
    /// Bounds a test declares: no value may leave them, whatever the parameters say.
    pub hard_min: Option<f64>,
    pub hard_max: Option<f64>,
}

/// `parent.column = factor * sum(child.column)` over the rows that reference each parent.
#[derive(Clone, Debug, PartialEq)]
pub struct Conserve {
    pub parent: (usize, usize),
    pub child_key: (usize, usize),
    pub child_value: (usize, usize),
    pub factor: f64,
}

/// `low <= high` on every row where neither is NULL.
#[derive(Clone, Debug, PartialEq)]
pub struct Order {
    pub table: usize,
    pub low: usize,
    pub high: usize,
}

#[derive(Clone, Debug, PartialEq)]
pub enum ParamKind {
    Rows {
        table: usize,
    },
    Shift {
        table: usize,
        column: usize,
    },
    Weight {
        table: usize,
        column: usize,
        value: usize,
    },
}

#[derive(Clone, Debug, PartialEq)]
pub struct Param {
    pub name: String,
    pub kind: ParamKind,
    pub low: f64,
    pub high: f64,
}

impl Plan {
    /// Read a plan from its JSON text.
    pub fn from_json(text: &str) -> Result<Plan, String> {
        let value: Value =
            serde_json::from_str(text).map_err(|e| format!("the plan is not JSON: {e}"))?;
        Plan::from_value(&value)
    }

    pub fn from_value(value: &Value) -> Result<Plan, String> {
        let root = value.as_object().ok_or("the plan is not an object")?;
        let seed = root.get("seed").map_or(Ok(1), |v| unsigned(v, "seed"))?;
        let start = match root.get("start") {
            Some(v) => parse_day(v.as_str().ok_or("start is not a date")?)?,
            None => parse_day("2024-01-01")?,
        };
        let days = match root.get("days") {
            Some(v) => {
                u32::try_from(unsigned(v, "days")?).map_err(|_| "days is too large".to_string())?
            }
            None => 365,
        };
        if days == 0 || days > MAX_DAYS {
            return Err(format!("days must be between 1 and {MAX_DAYS}"));
        }
        // The last day must still be a year a four-digit date can write.
        if start + i64::from(days) > parse_day("9999-12-31")? {
            return Err("the period ends after the year 9999".to_string());
        }
        let weekly = weights(
            root.get("weekly"),
            [1.0, 1.05, 1.05, 1.05, 1.1, 0.8, 0.7],
            "weekly",
        )?;
        let hours = weights(root.get("hours"), default_hours(), "hours")?;
        let listed = root
            .get("tables")
            .and_then(Value::as_array)
            .ok_or("the plan has no tables")?;
        if listed.is_empty() || listed.len() > MAX_TABLES {
            return Err(format!("a plan has between 1 and {MAX_TABLES} tables"));
        }
        // The names first: a foreign key points at a table that may come later in the list.
        let mut names: Vec<&str> = Vec::with_capacity(listed.len());
        for table in listed {
            let name = table
                .get("name")
                .and_then(Value::as_str)
                .ok_or("a table has no name")?;
            if names.contains(&name) {
                return Err(format!("table {name} is in the plan twice"));
            }
            names.push(name);
        }
        let mut tables = Vec::with_capacity(listed.len());
        for table in listed {
            tables.push(read_table(table, &names)?);
        }
        let mut plan = Plan {
            seed,
            start_day: start,
            days,
            weekly,
            hours,
            tables,
            conserves: Vec::new(),
            orders: Vec::new(),
        };
        plan.resolve_foreign_keys(listed)?;
        plan.conserves = read_conserves(&plan, root.get("conserves"))?;
        plan.orders = read_orders(&plan, root.get("orders"))?;
        plan.validate()?;
        Ok(plan)
    }

    fn resolve_foreign_keys(&mut self, listed: &[Value]) -> Result<(), String> {
        for (t, item) in listed.iter().enumerate() {
            let columns = item
                .get("columns")
                .and_then(Value::as_array)
                .map_or(&[][..], Vec::as_slice);
            for (c, raw) in columns.iter().enumerate() {
                if !matches!(self.tables[t].columns[c].spec, Spec::Foreign { .. }) {
                    continue;
                }
                let target = raw
                    .get("references")
                    .ok_or("a foreign key names no references")?;
                let table = target.get("table").and_then(Value::as_str).unwrap_or("");
                let column = target.get("column").and_then(Value::as_str).unwrap_or("");
                let parent = self
                    .tables
                    .iter()
                    .position(|p| p.name == table)
                    .ok_or_else(|| {
                        format!(
                            "{}.{} references {table}, which is not in the plan",
                            self.tables[t].name, self.tables[t].columns[c].name
                        )
                    })?;
                let key = self.tables[parent]
                    .columns
                    .iter()
                    .position(|k| k.name == column);
                let key = key
                    .filter(|&k| matches!(self.tables[parent].columns[k].spec, Spec::Key { .. }))
                    .ok_or_else(|| {
                        format!(
                            "{}.{} references {table}.{column}, which is not a key of the plan",
                            self.tables[t].name, self.tables[t].columns[c].name
                        )
                    })?;
                if let Spec::Foreign { table, column, .. } = &mut self.tables[t].columns[c].spec {
                    *table = parent;
                    *column = key;
                }
            }
        }
        Ok(())
    }

    fn validate(&self) -> Result<(), String> {
        for table in &self.tables {
            if table.rows == 0 {
                return Err(format!("table {} has no rows", table.name));
            }
            for column in &table.columns {
                if column.nulls > 0.0 && matches!(column.spec, Spec::Key { .. }) {
                    return Err(format!(
                        "{}.{} is a key and cannot be NULL",
                        table.name, column.name
                    ));
                }
            }
        }
        // A conserved parent column is drawn from its children, so it must not itself be a key,
        // and a table must not conserve into itself.
        for conserve in &self.conserves {
            if conserve.parent.0 == conserve.child_value.0 {
                return Err("a column cannot be the total of rows in its own table".to_string());
            }
        }
        Ok(())
    }

    /// Every parameter the calibration may move, in a fixed order: the row count of each table,
    /// the shift of each measure's mean, and the weight of each value of a tunable category.
    pub fn params(&self) -> Vec<Param> {
        let mut found = Vec::new();
        for (t, table) in self.tables.iter().enumerate() {
            found.push(Param {
                name: format!("rows[{}]", table.name),
                kind: ParamKind::Rows { table: t },
                low: 1e-4,
                high: 1e4,
            });
        }
        for (t, table) in self.tables.iter().enumerate() {
            for (c, column) in table.columns.iter().enumerate() {
                match &column.spec {
                    Spec::Measure(_) if !self.is_conserved(t, c) => found.push(Param {
                        name: format!("shift[{}.{}]", table.name, column.name),
                        kind: ParamKind::Shift {
                            table: t,
                            column: c,
                        },
                        low: 1e-3,
                        high: 1e3,
                    }),
                    Spec::Category {
                        values,
                        tunable: true,
                    } if values.len() > 1 => {
                        for (v, (value, _)) in values.iter().enumerate() {
                            found.push(Param {
                                name: format!("weight[{}.{}={value}]", table.name, column.name),
                                kind: ParamKind::Weight {
                                    table: t,
                                    column: c,
                                    value: v,
                                },
                                low: 1e-2,
                                high: 1e2,
                            });
                        }
                    }
                    _ => {}
                }
            }
        }
        found
    }

    pub fn is_conserved(&self, table: usize, column: usize) -> bool {
        self.conserves.iter().any(|c| c.parent == (table, column))
    }
}

fn default_hours() -> [f64; 24] {
    let mut hours = [0.0; 24];
    for (h, w) in hours.iter_mut().enumerate() {
        *w = match h {
            0..=5 => 0.15,
            6..=8 => 0.6,
            9..=20 => 1.0,
            _ => 0.5,
        };
    }
    hours
}

fn weights<const N: usize>(
    value: Option<&Value>,
    default: [f64; N],
    what: &str,
) -> Result<[f64; N], String> {
    let Some(value) = value else {
        return Ok(default);
    };
    let list = value
        .as_array()
        .filter(|l| l.len() == N)
        .ok_or_else(|| format!("{what} needs {N} weights"))?;
    let mut found = [0.0; N];
    for (slot, item) in found.iter_mut().zip(list) {
        *slot = item
            .as_f64()
            .filter(|w| w.is_finite() && *w >= 0.0)
            .ok_or_else(|| format!("{what} holds a weight that is not a number of at least 0"))?;
    }
    if found.iter().sum::<f64>() <= 0.0 {
        return Err(format!("{what} are all zero"));
    }
    Ok(found)
}

fn unsigned(value: &Value, what: &str) -> Result<u64, String> {
    value
        .as_u64()
        .ok_or_else(|| format!("{what} is not a whole number of at least 0"))
}

fn number(value: Option<&Value>, what: &str) -> Result<Option<f64>, String> {
    match value {
        None | Some(Value::Null) => Ok(None),
        Some(v) => v
            .as_f64()
            .filter(|n| n.is_finite())
            .map(Some)
            .ok_or_else(|| format!("{what} is not a finite number")),
    }
}

fn rate(value: Option<&Value>, what: &str) -> Result<f64, String> {
    let n = number(value, what)?.unwrap_or(0.0);
    if (0.0..=1.0).contains(&n) {
        Ok(n)
    } else {
        Err(format!("{what} is not between 0 and 1"))
    }
}

fn read_table(table: &Value, names: &[&str]) -> Result<Table, String> {
    let name = table
        .get("name")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    let rows = match table.get("rows") {
        Some(v) => unsigned(v, "rows")?,
        None => 1000,
    };
    let listed = table
        .get("columns")
        .and_then(Value::as_array)
        .ok_or_else(|| format!("table {name} has no columns"))?;
    if listed.is_empty() || listed.len() > MAX_COLUMNS {
        return Err(format!(
            "table {name} has between 1 and {MAX_COLUMNS} columns"
        ));
    }
    let mut columns: Vec<Column> = Vec::with_capacity(listed.len());
    for item in listed {
        let column = read_column(item, &name, names)?;
        if columns.iter().any(|c| c.name == column.name) {
            return Err(format!("{name}.{} is in the plan twice", column.name));
        }
        columns.push(column);
    }
    Ok(Table {
        name,
        rows,
        columns,
    })
}

fn read_column(item: &Value, table: &str, names: &[&str]) -> Result<Column, String> {
    let name = item
        .get("name")
        .and_then(Value::as_str)
        .ok_or_else(|| format!("a column of {table} has no name"))?
        .to_string();
    let here = format!("{table}.{name}");
    let kind = item
        .get("kind")
        .and_then(Value::as_str)
        .ok_or_else(|| format!("{here} has no kind"))?;
    let nulls = rate(item.get("null_rate"), &format!("{here} null_rate"))?;
    let min = number(item.get("min"), &format!("{here} min"))?;
    let max = number(item.get("max"), &format!("{here} max"))?;
    let hard_min = number(item.get("hard_min"), &format!("{here} hard_min"))?;
    let hard_max = number(item.get("hard_max"), &format!("{here} hard_max"))?;
    let mut unique = item.get("unique").and_then(Value::as_bool).unwrap_or(false);
    let spec = match kind {
        "key" => {
            unique = true;
            let start = match item.get("start") {
                Some(v) => v
                    .as_i64()
                    .ok_or_else(|| format!("{here} start is not a whole number"))?,
                None => 1,
            };
            let prefix = item.get("prefix").and_then(Value::as_str);
            let width = item.get("width").and_then(Value::as_u64).unwrap_or(0);
            let text = prefix.map(|p| KeyText {
                prefix: p.to_string(),
                width: usize::try_from(width).unwrap_or(0).min(32),
            });
            Spec::Key { start, text }
        }
        "foreign_key" => {
            let references = item
                .get("references")
                .ok_or_else(|| format!("{here} names no references"))?;
            let target = references
                .get("table")
                .and_then(Value::as_str)
                .unwrap_or("");
            if !names.contains(&target) {
                return Err(format!(
                    "{here} references {target}, which is not in the plan"
                ));
            }
            let skew = number(item.get("skew"), &format!("{here} skew"))?.unwrap_or(1.0);
            if !(1.0..=16.0).contains(&skew) {
                return Err(format!("{here} skew is not between 1 and 16"));
            }
            Spec::Foreign {
                table: 0,
                column: 0,
                skew,
                cover: item.get("cover").and_then(Value::as_bool).unwrap_or(false),
            }
        }
        "category" => {
            let listed = item
                .get("values")
                .and_then(Value::as_array)
                .ok_or_else(|| format!("{here} has no values"))?;
            if listed.is_empty() || listed.len() > MAX_VALUES {
                return Err(format!("{here} has between 1 and {MAX_VALUES} values"));
            }
            let mut values = Vec::with_capacity(listed.len());
            for entry in listed {
                let value = entry
                    .get("value")
                    .and_then(Value::as_str)
                    .ok_or_else(|| format!("{here} has a value that is not text"))?;
                let weight = number(entry.get("weight"), &format!("{here} weight"))?.unwrap_or(1.0);
                if weight < 0.0 {
                    return Err(format!("{here} has a negative weight"));
                }
                values.push((value.to_string(), weight));
            }
            if values.iter().map(|(_, w)| w).sum::<f64>() <= 0.0 {
                return Err(format!("{here} has no value with a weight above zero"));
            }
            let tunable = item
                .get("tunable")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            Spec::Category { values, tunable }
        }
        "measure" => {
            let number_kind = match item.get("type").and_then(Value::as_str).unwrap_or("float") {
                "int" => Number::Int,
                "decimal" => {
                    let scale = item.get("scale").and_then(Value::as_u64).unwrap_or(2);
                    Number::Decimal(
                        u8::try_from(scale)
                            .ok()
                            .filter(|s| *s <= 9)
                            .ok_or_else(|| format!("{here} scale is above 9"))?,
                    )
                }
                "float" => Number::Float,
                other => return Err(format!("{here} has the measure type {other}")),
            };
            let lo = min.or(hard_min);
            let hi = max.or(hard_max);
            let shape = match item.get("dist").and_then(Value::as_str) {
                Some("uniform") | None
                    if lo.is_some() && hi.is_some() && item.get("mean").is_none() =>
                {
                    let (lo, hi) = (lo.unwrap_or(0.0), hi.unwrap_or(1.0));
                    if lo > hi {
                        return Err(format!("{here} has a minimum above its maximum"));
                    }
                    Shape::Uniform { min: lo, max: hi }
                }
                Some("uniform") => Shape::Uniform {
                    min: lo.unwrap_or(0.0),
                    max: hi.unwrap_or(100.0),
                },
                _ => {
                    let mean = number(item.get("mean"), &format!("{here} mean"))?
                        .or_else(|| lo.zip(hi).map(|(a, b)| (a + b) / 2.0))
                        .unwrap_or(50.0);
                    let sigma = number(item.get("sigma"), &format!("{here} sigma"))?.unwrap_or(0.5);
                    if mean <= 0.0 || sigma < 0.0 {
                        return Err(format!(
                            "{here} needs a mean above zero and a spread of at least 0"
                        ));
                    }
                    Shape::LogNormal { mean, sigma }
                }
            };
            if let (Some(a), Some(b)) = (hard_min, hard_max)
                && a > b
            {
                return Err(format!("{here} has a hard minimum above its hard maximum"));
            }
            Spec::Measure(Measure {
                shape,
                number: number_kind,
                hard_min,
                hard_max,
            })
        }
        "date" => Spec::Day {
            monotone: item
                .get("monotone")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        },
        "timestamp" => Spec::Moment {
            monotone: item
                .get("monotone")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        },
        "text" => {
            let cardinality = match item.get("cardinality") {
                Some(v) => unsigned(v, &format!("{here} cardinality"))?,
                None => 1000,
            };
            if cardinality == 0 || cardinality > u64::from(u32::MAX) {
                return Err(format!(
                    "{here} cardinality is not between 1 and {}",
                    u32::MAX
                ));
            }
            let prefix = item
                .get("prefix")
                .and_then(Value::as_str)
                .unwrap_or(&name)
                .to_string();
            Spec::Text {
                prefix,
                cardinality,
            }
        }
        "flag" => Spec::Flag {
            p_true: rate(item.get("p_true"), &format!("{here} p_true"))?.clamp(0.0, 1.0),
        },
        other => return Err(format!("{here} has the kind {other}")),
    };
    Ok(Column {
        name,
        nulls,
        spec,
        unique,
    })
}

fn locate(plan: &Plan, pair: Option<&Value>, what: &str) -> Result<(usize, usize), String> {
    let list = pair
        .and_then(Value::as_array)
        .filter(|l| l.len() == 2)
        .ok_or_else(|| format!("{what} is not a [table, column] pair"))?;
    let table = list[0].as_str().unwrap_or("");
    let column = list[1].as_str().unwrap_or("");
    let t = plan
        .tables
        .iter()
        .position(|x| x.name == table)
        .ok_or_else(|| format!("{what} names {table}, which is not in the plan"))?;
    let c = plan.tables[t]
        .columns
        .iter()
        .position(|x| x.name == column)
        .ok_or_else(|| format!("{what} names {table}.{column}, which is not in the plan"))?;
    Ok((t, c))
}

fn read_conserves(plan: &Plan, value: Option<&Value>) -> Result<Vec<Conserve>, String> {
    let Some(list) = value.and_then(Value::as_array) else {
        return Ok(Vec::new());
    };
    let mut found = Vec::new();
    for item in list {
        let parent = locate(plan, item.get("parent"), "a conservation's parent")?;
        let child_key = locate(plan, item.get("child_key"), "a conservation's child_key")?;
        let child_value = locate(
            plan,
            item.get("child_value"),
            "a conservation's child_value",
        )?;
        let factor = number(item.get("factor"), "a conservation's factor")?.unwrap_or(1.0);
        match plan.tables[parent.0].columns[parent.1].spec {
            Spec::Measure(_) => {}
            _ => return Err("a conservation's parent column is not a measure".to_string()),
        }
        match plan.tables[child_value.0].columns[child_value.1].spec {
            Spec::Measure(_) => {}
            _ => return Err("a conservation's child_value column is not a measure".to_string()),
        }
        match plan.tables[child_key.0].columns[child_key.1].spec {
            Spec::Foreign { table, .. } if table == parent.0 && child_key.0 == child_value.0 => {}
            _ => return Err("a conservation's child_key is not a foreign key to the parent's table, in the child's table".to_string()),
        }
        found.push(Conserve {
            parent,
            child_key,
            child_value,
            factor,
        });
    }
    Ok(found)
}

fn read_orders(plan: &Plan, value: Option<&Value>) -> Result<Vec<Order>, String> {
    let Some(list) = value.and_then(Value::as_array) else {
        return Ok(Vec::new());
    };
    let mut found = Vec::new();
    for item in list {
        let low = locate(plan, item.get("low"), "an ordering's low")?;
        let high = locate(plan, item.get("high"), "an ordering's high")?;
        if low.0 != high.0 {
            return Err("an ordering's two columns are in different tables".to_string());
        }
        for (t, c) in [low, high] {
            if !matches!(
                plan.tables[t].columns[c].spec,
                Spec::Day { .. } | Spec::Moment { .. } | Spec::Measure(_)
            ) {
                return Err(
                    "an ordering holds a column that is not a date, a timestamp or a measure"
                        .to_string(),
                );
            }
        }
        found.push(Order {
            table: low.0,
            low: low.1,
            high: high.1,
        });
    }
    Ok(found)
}

/// The days in a month of the proleptic Gregorian calendar, so that 2024-02-30 is no date.
fn days_in(year: i64, month: i64) -> i64 {
    match month {
        2 if year % 4 == 0 && (year % 100 != 0 || year % 400 == 0) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// Days since 1970-01-01 of a `YYYY-MM-DD` date (the proleptic Gregorian calendar).
pub fn parse_day(text: &str) -> Result<i64, String> {
    let mut parts = text.split('-');
    let bad = || format!("{text} is not a date written YYYY-MM-DD");
    let year: i64 = parts.next().and_then(|p| p.parse().ok()).ok_or_else(bad)?;
    let month: i64 = parts.next().and_then(|p| p.parse().ok()).ok_or_else(bad)?;
    let day: i64 = parts.next().and_then(|p| p.parse().ok()).ok_or_else(bad)?;
    if parts.next().is_some()
        || !(1..=12).contains(&month)
        || !(1..=days_in(year, month)).contains(&day)
        || !(1..=9999).contains(&year)
    {
        return Err(bad());
    }
    let y = if month <= 2 { year - 1 } else { year };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let doy = (153 * (if month > 2 { month - 3 } else { month + 9 }) + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    Ok(era * 146_097 + doe - 719_468)
}

/// `(year, month, day)` of a day count since 1970-01-01.
pub fn civil(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = u32::try_from(doy - (153 * mp + 2) / 5 + 1).unwrap_or(1);
    let month = u32::try_from(if mp < 10 { mp + 3 } else { mp - 9 }).unwrap_or(1);
    let year = yoe + era * 400 + i64::from(month <= 2);
    (year, month, day)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tiny() -> String {
        r#"{"seed":3,"tables":[
          {"name":"s.customers","rows":50,"columns":[
            {"name":"id","kind":"key"},
            {"name":"segment","kind":"category","values":[{"value":"a","weight":2},{"value":"b","weight":1}],"tunable":true}]},
          {"name":"s.orders","rows":100,"columns":[
            {"name":"id","kind":"key"},
            {"name":"customer_id","kind":"foreign_key","references":{"table":"s.customers","column":"id"}},
            {"name":"total","kind":"measure","type":"decimal","scale":2,"mean":40,"sigma":0.4,"hard_min":0},
            {"name":"placed","kind":"date"}]}]}"#
            .to_string()
    }

    #[test]
    fn a_plan_is_read_with_its_foreign_keys_resolved() {
        let plan = Plan::from_json(&tiny()).unwrap();
        assert_eq!(plan.seed, 3);
        assert_eq!(plan.tables.len(), 2);
        match plan.tables[1].columns[1].spec {
            Spec::Foreign {
                table,
                column,
                skew,
                ..
            } => {
                assert_eq!((table, column), (0, 0));
                assert!((skew - 1.0).abs() < f64::EPSILON);
            }
            ref other => panic!("{other:?}"),
        }
    }

    #[test]
    fn the_parameters_are_rows_then_shifts_then_weights() {
        let names: Vec<String> = Plan::from_json(&tiny())
            .unwrap()
            .params()
            .into_iter()
            .map(|p| p.name)
            .collect();
        assert_eq!(
            names,
            [
                "rows[s.customers]",
                "rows[s.orders]",
                "weight[s.customers.segment=a]",
                "weight[s.customers.segment=b]",
                "shift[s.orders.total]"
            ]
        );
    }

    #[test]
    fn mistakes_in_a_plan_are_messages() {
        for (edit, wanted) in [
            (
                tiny().replace(
                    "\"s.customers\",\"column\":\"id\"",
                    "\"s.nowhere\",\"column\":\"id\"",
                ),
                "not in the plan",
            ),
            (
                tiny().replace("\"column\":\"id\"}},", "\"column\":\"segment\"}},"),
                "not a key",
            ),
            (
                tiny().replace("\"kind\":\"date\"", "\"kind\":\"colour\""),
                "has the kind colour",
            ),
            (tiny().replace("\"rows\":50", "\"rows\":0"), "has no rows"),
            ("[]".to_string(), "not an object"),
            ("{".to_string(), "not JSON"),
        ] {
            let error = Plan::from_json(&edit).unwrap_err();
            assert!(error.contains(wanted), "{error} should contain {wanted}");
        }
    }

    #[test]
    fn dates_round_trip_through_day_counts() {
        for text in ["1970-01-01", "2000-02-29", "2024-12-31", "1999-03-01"] {
            let days = parse_day(text).unwrap();
            let (y, m, d) = civil(days);
            assert_eq!(format!("{y:04}-{m:02}-{d:02}"), text);
        }
        assert_eq!(parse_day("1970-01-02").unwrap(), 1);
        assert!(parse_day("2024-13-01").is_err());
        assert!(parse_day("2024-02-30").is_err());
        assert!(parse_day("2023-02-29").is_err());
        assert!(parse_day("2024-02-29").is_ok());
        assert!(parse_day("0000-01-01").is_err());
        assert!(parse_day("nonsense").is_err());
    }

    #[test]
    fn a_period_that_ends_after_year_9999_is_refused() {
        let plan = |start: &str, days: u32| {
            Plan::from_json(&format!(
                r#"{{"start":"{start}","days":{days},"tables":[
                  {{"name":"s.t","rows":3,"columns":[{{"name":"id","kind":"key"}}]}}]}}"#
            ))
        };
        assert!(plan("2024-01-01", 366).is_ok());
        assert!(plan("9999-01-01", 365 * 10).is_err());
        assert!(plan("2024-02-30", 10).is_err());
    }
}

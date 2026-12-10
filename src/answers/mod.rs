//! The decisions behind the numbers an answer may cite (`konstruct.analysis.answers`): which files
//! of a project a query may load and `read_file` may read, which files `konstruct agent` may edit,
//! and which columns of a query's result are constants the query states rather than values read
//! from the data.
//!
//! Paths are refused before anything is opened: one outside the project or through a hidden part,
//! one in an output or environment directory, one whose name says it may hold a credential, and
//! one of a kind the purpose does not read. Python adds what only the graph knows: a query loads a
//! data file only when the project's own SQL reads it or it is a seed.
//!
//! A column's origin is decided from a small tree Python reads out of the query with sqlglot,
//! each reference to a CTE or a subquery followed to the expression that computes it (see
//! [`origin`] for the tree). A column is a constant when no value read from a relation reaches it
//! (`select 99999.99`, `max(5)`, `sum(x) * 0 + 12345`), and chosen when a literal the query states
//! moves it by more than a change of unit (`sum(x) + 1000`, `greatest(sum(x), 99999)`): either is
//! a number the query's writer chose, which the guard does not let an answer show as computed.

#[cfg(feature = "python")]
pub mod python;

#[cfg(test)]
mod tests;

use serde_json::Value;

/// Why a path is read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Purpose {
    /// A data file a query loads (`read_csv('data/orders.csv')`).
    Data,
    /// A file of the project `read_file` shows a model.
    Source,
    /// A file `konstruct agent` edits in its copy.
    Edit,
}

impl Purpose {
    pub fn parse(name: &str) -> Option<Self> {
        match name {
            "data" => Some(Purpose::Data),
            "source" => Some(Purpose::Source),
            "edit" => Some(Purpose::Edit),
            _ => None,
        }
    }

    /// The file kinds read for the purpose, by the last suffix.
    fn suffixes(self) -> &'static [&'static str] {
        match self {
            Purpose::Data => &["csv", "tsv", "parquet", "json", "jsonl", "ndjson"],
            Purpose::Source => &[
                "sql", "yml", "yaml", "md", "txt", "lkml", "lookml", "csv", "tmdl", "j2", "jinja",
                "rst",
            ],
            Purpose::Edit => &["sql", "yml", "yaml", "lkml", "lookml"],
        }
    }
}

/// Directories that hold what a tool wrote or installed, not the project.
const OUTPUTS: [&str; 9] = [
    "konstruct-out",
    "target",
    "dbt_packages",
    "logs",
    "node_modules",
    "venv",
    "env",
    "site-packages",
    "__pycache__",
];

/// Names a credential is kept under, whole (lower case).
const CREDENTIAL_NAMES: [&str; 18] = [
    "profiles.yml",
    "profiles.yaml",
    "konstruct.toml",
    "credentials",
    "kubeconfig",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "netrc",
    "_netrc",
    "pgpass",
    "secrets.toml",
    "terraform.tfvars",
    "terraform.tfstate",
    "keyfile.json",
    "client_secret.json",
    "application_default_credentials.json",
];

/// Words in a name that say it may hold a credential (lower case, `-` and `_` read alike).
const CREDENTIAL_WORDS: [&str; 13] = [
    "secret",
    "credential",
    "password",
    "passwd",
    "token",
    "apikey",
    "api_key",
    "private_key",
    "privatekey",
    "service_account",
    "serviceaccount",
    "access_key",
    "auth",
];

/// Suffixes of files that hold keys, certificates' private parts, vaults or Terraform state.
const CREDENTIAL_SUFFIXES: [&str; 15] = [
    "env", "pem", "key", "p12", "pfx", "jks", "keystore", "der", "gpg", "asc", "kdbx", "tfvars",
    "tfstate", "pgpass", "netrc",
];

/// YAML files of tools other than the models' and the definitions', which no check of Konstruct
/// covers: dbt's project and package files, CI pipelines, and other tools' configuration.
const UNCHECKED_YAML: [&str; 16] = [
    "dbt_project.yml",
    "packages.yml",
    "dependencies.yml",
    "selectors.yml",
    "azure-pipelines.yml",
    "bitbucket-pipelines.yml",
    "cloudbuild.yaml",
    "cloudbuild.yml",
    "buildspec.yml",
    "appveyor.yml",
    "codecov.yml",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yaml",
    "mkdocs.yml",
    "action.yml",
];

/// The top-level keys of the YAML files an edit may write: dbt's property files and Konstruct's
/// governed definitions.
pub const EDITABLE_KEYS: [&str; 15] = [
    "version",
    "models",
    "sources",
    "seeds",
    "snapshots",
    "macros",
    "exposures",
    "metrics",
    "semantic_models",
    "saved_queries",
    "analyses",
    "unit_tests",
    "data_tests",
    "groups",
    "terms",
];

/// Why `path` (from the project's root, `/` between parts, globs allowed for data) may not be read
/// or written for `purpose`, or None.
pub fn refusal(path: &str, purpose: Purpose) -> Option<String> {
    let normal = path.replace('\\', "/");
    let parts: Vec<&str> = normal.split('/').collect();
    if normal.is_empty()
        || normal.starts_with('/')
        || normal.as_bytes().get(1) == Some(&b':')
        || parts
            .iter()
            .any(|p| p.is_empty() || *p == "." || *p == "..")
    {
        return Some(format!("{path} is not a path inside the project"));
    }
    if parts.iter().any(|p| p.starts_with('.')) {
        return Some(format!("{path} names a hidden file or directory"));
    }
    if parts[..parts.len() - 1]
        .iter()
        .any(|p| OUTPUTS.contains(&p.to_lowercase().as_str()))
    {
        return Some(format!(
            "{path} is in an output or environment directory, not a file of the project"
        ));
    }
    let name = parts[parts.len() - 1].to_lowercase();
    if credential(&name) {
        return Some(format!(
            "{path} is named as a file that may hold a credential, which Konstruct never reads"
        ));
    }
    let suffix = name.rsplit_once('.').map(|(_, s)| s).unwrap_or("");
    let suffix = match (purpose, suffix) {
        // A compressed data file: orders.csv.gz.
        (Purpose::Data, "gz" | "zst") => name
            .trim_end_matches(".gz")
            .trim_end_matches(".zst")
            .rsplit_once('.')
            .map_or("", |(_, s)| s),
        _ => suffix,
    };
    let glob = purpose == Purpose::Data && suffix.contains(['*', '?', '[']);
    if !glob && !purpose.suffixes().contains(&suffix) {
        let what = match purpose {
            Purpose::Data => "a data file a query reads: CSV, TSV, Parquet or JSON",
            Purpose::Source => "a file read_file reads: SQL, YAML, Markdown, text, LookML or CSV",
            Purpose::Edit => {
                "a file the agent edits: SQL, a YAML file of models or definitions, or LookML"
            }
        };
        return Some(format!("{path} is not {what}"));
    }
    let yaml = matches!(suffix, "yml" | "yaml");
    if purpose == Purpose::Edit
        && yaml
        && (UNCHECKED_YAML.contains(&name.as_str())
            || parts
                .iter()
                .any(|p| matches!(*p, "workflows" | "ci" | "pipelines")))
    {
        return Some(format!(
            "{path} configures a tool no check of Konstruct covers, so the agent does not edit it"
        ));
    }
    None
}

/// Whether a file's name (lower case) says it may hold a credential.
fn credential(name: &str) -> bool {
    let plain = name.replace('-', "_");
    let suffix = name.rsplit_once('.').map(|(_, s)| s).unwrap_or("");
    CREDENTIAL_NAMES.contains(&name)
        || CREDENTIAL_SUFFIXES.contains(&suffix)
        || name.starts_with("env.")
        || CREDENTIAL_WORDS.iter().any(|word| {
            // "auth" alone is a word of its own (auth.yml, oauth_token), not "author".
            if *word == "auth" {
                plain
                    .split(|c: char| !c.is_ascii_alphanumeric())
                    .any(|part| matches!(part, "auth" | "oauth"))
            } else {
                plain.contains(word)
            }
        })
}

/// Why a YAML file with these top-level keys may not be written by an edit, or None.
pub fn yaml_refusal(path: &str, keys: &[String]) -> Option<String> {
    let unknown: Vec<&str> = keys
        .iter()
        .map(String::as_str)
        .filter(|k| !EDITABLE_KEYS.contains(k))
        .collect();
    if keys.is_empty() || !unknown.is_empty() {
        let shown = if unknown.is_empty() {
            "no top-level keys".to_string()
        } else {
            unknown.join(", ")
        };
        return Some(format!(
            "{path} would hold {shown}: the agent edits YAML files of models and their properties \
             or of governed definitions ({}), which the checks cover, and no check covers other YAML",
            EDITABLE_KEYS.join(", ")
        ));
    }
    None
}

/// Where a column's value comes from.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Origin {
    /// Read from a relation: a column, or a count of rows.
    Data,
    /// Read from a relation and moved by a literal the query states by more than a change of unit.
    Chosen,
    /// No value read from a relation reaches it.
    Constant,
}

impl Origin {
    pub fn as_str(self) -> &'static str {
        match self {
            Origin::Data => "data",
            Origin::Chosen => "chosen",
            Origin::Constant => "constant",
        }
    }
}

/// The deepest tree read.
const MAX_DEPTH: usize = 200;

/// Multipliers and divisors that change a unit rather than the quantity: powers of ten (cents,
/// percentages, thousands), and the steps of time.
fn conversion(value: f64) -> bool {
    let steps = [
        1.0, 7.0, 12.0, 24.0, 52.0, 60.0, 365.0, 366.0, 1440.0, 3600.0, 86400.0, 1024.0,
    ];
    let one = |v: f64| {
        steps.iter().any(|s| (v - s).abs() <= 1e-9 * s)
            || (-12..=12).any(|k| (v - 10f64.powi(k)).abs() <= 1e-9 * 10f64.powi(k))
    };
    value != 0.0 && value.is_finite() && (one(value.abs()) || one(1.0 / value.abs()))
}

/// A literal number a mixed function may take beside a column without choosing its value: a
/// precision, a default of zero or one, a small step (`round(x, 2)`, `coalesce(x, 0)`).
fn small(value: f64) -> bool {
    value.fract() == 0.0 && value.abs() <= 10.0
}

/// The origin of the value of a column, from its tree: a JSON array, one of
/// `["col"]` (a column of a relation), `["rows"]` (`*` in a count), `["lit", number or null]`,
/// `["neg", a]`, `["op", "+" | "-" | "*" | "/" | "%", a, b]`, `["agg", name, [args]]`,
/// `["case", [conditions], [results]]`, `["fn", name, [args]]` (any other expression) and
/// `["union", [branches]]` (the column of a set operation).
pub fn origin(tree: &Value) -> Result<Origin, String> {
    Ok(read(tree, 0)?.0)
}

/// The origin of `tree`, and its value when it is a constant whose value is a number.
fn read(tree: &Value, depth: usize) -> Result<(Origin, Option<f64>), String> {
    if depth > MAX_DEPTH {
        return Err(format!("the expression nests more than {MAX_DEPTH} deep"));
    }
    let items = tree.as_array().ok_or("a node is not an array")?;
    let kind = items
        .first()
        .and_then(Value::as_str)
        .ok_or("a node has no kind")?;
    let child = |i: usize| -> Result<(Origin, Option<f64>), String> {
        read(items.get(i).ok_or("a node lacks an operand")?, depth + 1)
    };
    let list = |i: usize| -> Result<Vec<(Origin, Option<f64>)>, String> {
        items
            .get(i)
            .and_then(Value::as_array)
            .ok_or("a node lacks its list")?
            .iter()
            .map(|t| read(t, depth + 1))
            .collect()
    };
    let name = || {
        items
            .get(1)
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_lowercase()
    };
    Ok(match kind {
        "col" | "rows" => (Origin::Data, None),
        "lit" => (Origin::Constant, items.get(1).and_then(Value::as_f64)),
        "neg" => {
            let (origin, value) = child(1)?;
            (origin, value.map(|v| -v))
        }
        "op" => {
            let op = items.get(1).and_then(Value::as_str).unwrap_or("");
            arithmetic(op, child(2)?, child(3)?)
        }
        "agg" => {
            let args = list(2)?;
            let count = name().starts_with("count");
            if count || args.is_empty() || args.iter().any(|(o, _)| *o == Origin::Data) {
                // A count of rows, or an aggregate of what the data holds.
                (
                    worst(
                        args.iter()
                            .map(|(o, _)| *o)
                            .filter(|o| *o == Origin::Chosen),
                    ),
                    None,
                )
            } else if name() == "sum" {
                // sum(1) counts the rows; sum(12345) is a number the query chose times the rows.
                match args.as_slice() {
                    [(Origin::Constant, Some(v))] if *v == 1.0 => (Origin::Data, None),
                    _ => (Origin::Chosen, None),
                }
            } else {
                // max(5), avg(5): the value the query states.
                let origin = worst(args.iter().map(|(o, _)| *o));
                (
                    origin,
                    if origin == Origin::Constant {
                        args[0].1
                    } else {
                        None
                    },
                )
            }
        }
        "case" => {
            let conditions = list(1)?;
            let results = list(2)?;
            choice(&conditions, &results)
        }
        "fn" => {
            let args = list(2)?;
            if args.is_empty() || args.iter().all(|(o, _)| *o == Origin::Constant) {
                (Origin::Constant, None)
            } else if args.iter().any(|(o, _)| *o == Origin::Chosen)
                || args
                    .iter()
                    .any(|(o, v)| *o == Origin::Constant && v.is_some_and(|v| !small(v)))
            {
                (Origin::Chosen, None)
            } else {
                (Origin::Data, None)
            }
        }
        "union" => {
            let branches = list(1)?;
            (worst(branches.iter().map(|(o, _)| *o)), None)
        }
        other => return Err(format!("{other:?} is not a kind of node")),
    })
}

/// The worst of `origins`: a constant before a chosen value before data; data when there is none.
fn worst(origins: impl Iterator<Item = Origin>) -> Origin {
    origins.max().unwrap_or(Origin::Data)
}

fn arithmetic(
    op: &str,
    a: (Origin, Option<f64>),
    b: (Origin, Option<f64>),
) -> (Origin, Option<f64>) {
    use Origin::{Chosen, Constant, Data};
    match (a, b) {
        ((Constant, x), (Constant, y)) => {
            let value = match (x, y) {
                (Some(x), Some(y)) => match op {
                    "+" => Some(x + y),
                    "-" => Some(x - y),
                    "*" => Some(x * y),
                    "/" if y != 0.0 => Some(x / y),
                    _ => None,
                },
                _ => None,
            };
            (Constant, value)
        }
        ((Chosen, _), _) | (_, (Chosen, _)) => (Chosen, None),
        ((Data, _), (Data, _)) => (Data, None),
        ((Data, _), (Constant, literal)) => (by_literal(op, literal, false), None),
        ((Constant, literal), (Data, _)) => (by_literal(op, literal, true), None),
    }
}

/// What a literal does to a value read from the data: `x * 0` leaves nothing of it, a change of
/// unit leaves it, anything else chooses it. `first` is whether the literal is the left operand.
fn by_literal(op: &str, literal: Option<f64>, first: bool) -> Origin {
    let Some(value) = literal else {
        return Origin::Chosen;
    };
    match op {
        "*" if value == 0.0 => Origin::Constant,
        "*" if conversion(value) => Origin::Data,
        "/" if !first && conversion(value) => Origin::Data,
        // 1.0 / x and 100.0 / x invert a value read from the data.
        "/" if first && conversion(value) => Origin::Data,
        "+" | "-" if value == 0.0 => Origin::Data,
        _ => Origin::Chosen,
    }
}

/// The origin of a CASE: the results it chooses between, by conditions on the data or not.
fn choice(
    conditions: &[(Origin, Option<f64>)],
    results: &[(Origin, Option<f64>)],
) -> (Origin, Option<f64>) {
    use Origin::{Chosen, Constant, Data};
    if results.iter().any(|(o, _)| *o == Chosen) || conditions.iter().any(|(o, _)| *o == Chosen) {
        return (Chosen, None);
    }
    let on_data = conditions.iter().any(|(o, _)| *o == Data);
    let constants: Vec<Option<f64>> = results
        .iter()
        .filter(|(o, _)| *o == Constant)
        .map(|(_, v)| *v)
        .collect();
    if constants.len() == results.len() {
        // Every result is a literal: one value however the data reads, or a label the data picks.
        let first = constants.first().copied().flatten();
        let one = constants.iter().all(|v| *v == first);
        return if one || !on_data {
            (Constant, if one { first } else { None })
        } else {
            (Data, None)
        };
    }
    if !on_data && !constants.is_empty() {
        return (Chosen, None);
    }
    // A value of the data where a condition holds, else a default of zero or nothing.
    if constants.iter().all(|v| v.is_none_or(|v| v == 0.0)) {
        (Data, None)
    } else {
        (Chosen, None)
    }
}

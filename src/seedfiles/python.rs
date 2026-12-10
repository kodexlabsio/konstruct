//! `konstruct._core`'s `seedfiles_*` functions: the seeds of a graph, a seed's bytes, and the seeds
//! read into a DuckDB connection.

use std::ffi::OsString;
use std::path::{Path, PathBuf};

use pyo3::exceptions::{PyIndexError, PyOSError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};

use super::{Copied, Failure};
use crate::python::{key, string};

/// `OSError(message)`, where `message` is a key, so a lone surrogate in it is kept.
fn refused(py: Python<'_>, message: &str) -> PyErr {
    match string(py, message) {
        Ok(text) => PyOSError::new_err(text.unbind()),
        Err(error) => error,
    }
}

/// The `OSError` for a path that is no file of the project: one outside it, or a device, which
/// is no regular file.
fn refusal(py: Python<'_>, relative: &str, why: &super::Refusal) -> PyErr {
    match why {
        super::Refusal::Outside => {
            refused(py, &format!("{relative} is not a path inside the project"))
        }
        super::Refusal::Device(joined) => refused(py, &format!("{joined} is not a regular file")),
    }
}

/// The `OSError` Python's `os.read` raises for `error`: the code and the system's text, no name.
fn read_error(py: Python<'_>, error: &std::io::Error) -> PyErr {
    let Some(code) = error.raw_os_error() else {
        return PyErr::from(std::io::Error::new(error.kind(), error.to_string()));
    };
    let built = py.import("builtins").and_then(|builtins| {
        builtins
            .getattr("OSError")?
            .call1((code, super::message(code)))
    });
    match built {
        Ok(made) => PyErr::from_value(made),
        Err(other) => other,
    }
}

/// The `OSError` Python's `os` functions raise for `failure`, where `parts` are the keys of the
/// components opened and `root` is what the caller gave for the project.
fn failure_error(
    py: Python<'_>,
    failure: &Failure,
    root: &Bound<'_, PyAny>,
    parts: &[&str],
) -> PyResult<PyErr> {
    let joined = parts.join("/");
    Ok(match failure {
        Failure::NotRegular => refused(py, &format!("{joined} is not a regular file")),
        Failure::HardLink => refused(py, &format!("{joined} has another hard link")),
        Failure::Changed => refused(py, &format!("{joined} changed while it was opened")),
        Failure::Link(path) => refused(py, &format!("{} is a link", path.to_string_lossy())),
        Failure::System(code, at) => {
            let os_error = py.import("builtins")?.getattr("OSError")?;
            #[cfg(unix)]
            let made = {
                // `os.open` names what it was given: the project's root as a path, a component
                // as a string.
                let filename: Bound<'_, PyAny> = match at {
                    None => py.import("os")?.call_method1("fspath", (root,))?,
                    Some(at) => string(py, parts[*at])?.into_any(),
                };
                os_error.call1((*code, super::message(*code), filename))?
            };
            #[cfg(windows)]
            let made = {
                // `os.lstat` names the path so far, and Windows gives the system's own code,
                // from which Python works out `errno` and the kind of error.
                let mut named = vec![root.clone()];
                if let Some(at) = at {
                    for part in &parts[..=*at] {
                        named.push(string(py, part)?.into_any());
                    }
                }
                let path = py
                    .import("pathlib")?
                    .getattr("Path")?
                    .call1(pyo3::types::PyTuple::new(py, named)?)?;
                let filename = py.import("os")?.call_method1("fspath", (path,))?;
                os_error.call1((py.None(), super::message(*code), filename, *code))?
            };
            PyErr::from_value(made)
        }
    })
}

/// The components as the file system names them (`os.fsencode`, which refuses what it cannot):
/// those before the first it refuses, and the refusal. Python encodes a component as it reaches
/// it, so a directory that cannot be opened is reported before a component that cannot be named.
fn system_names(py: Python<'_>, parts: &[&str]) -> (Vec<OsString>, Option<PyErr>) {
    let mut names = Vec::with_capacity(parts.len());
    for part in parts {
        match string(py, part).and_then(|text| text.extract::<OsString>()) {
            Ok(name) => names.push(name),
            Err(error) => return (names, Some(error)),
        }
    }
    (names, None)
}

/// The file `root/parts`, opened as [`super::open`] does, with the Python errors.
fn open_file(
    py: Python<'_>,
    root: &Bound<'_, PyAny>,
    root_path: &Path,
    parts: &[&str],
) -> PyResult<std::fs::File> {
    let (names, unnamed) = system_names(py, parts);
    let walked = match unnamed {
        None => py.detach(|| super::open(root_path, &names)).map(Some),
        Some(_) => py.detach(|| super::walk(root_path, &names)).map(|()| None),
    };
    match walked {
        Ok(Some(file)) => Ok(file),
        Ok(None) => Err(unnamed.expect("a component that cannot be named")),
        Err(failure) => Err(failure_error(py, &failure, root, parts)?),
    }
}

/// Each dbt seed of the graph whose CSV file is a regular file inside `root`, as `(relation,
/// path, delimiter, column types)` in node order; one whose path is absolute, leaves the
/// project, runs through `.git` or a link, or is not a regular file is left out.
#[pyfunction]
#[allow(clippy::type_complexity)]
pub(crate) fn seedfiles_find<'py>(
    py: Python<'py>,
    graph: &Bound<'py, PyAny>,
    root: &Bound<'py, PyAny>,
) -> PyResult<
    Vec<(
        Bound<'py, PyAny>,
        Bound<'py, PyString>,
        Bound<'py, PyAny>,
        Bound<'py, PyDict>,
    )>,
> {
    let root_path: PathBuf = root.extract()?;
    let mapping = py.import("collections.abc")?.getattr("Mapping")?;
    let mut found = Vec::new();
    for node in graph.getattr("nodes")?.call_method0("values")?.try_iter()? {
        let node = node?;
        if node.getattr("kind")?.ne("seed")? || !node.getattr("relation")?.is_truthy()? {
            continue;
        }
        let path = node.getattr("path")?;
        if !path.is_truthy()? || !path.call_method1("endswith", (".csv",))?.is_truthy()? {
            continue;
        }
        let path = path.cast_into::<PyString>()?;
        let path_key = key(&path)?;
        let Ok(parts) = super::parts(&path_key) else {
            continue;
        };
        match open_file(py, root, &root_path, &parts) {
            Ok(_) => {}
            Err(error) if error.is_instance_of::<PyOSError>(py) => continue,
            Err(error) => return Err(error),
        }
        let attrs = node.getattr("attrs")?;
        let given = attrs.call_method1("get", ("delimiter",))?;
        let delimiter = match given.cast::<PyString>() {
            Ok(text) => {
                let wanted = key(text)?;
                if super::delimiter(Some(&wanted)) == &*wanted {
                    given.clone()
                } else {
                    PyString::new(py, ",").into_any()
                }
            }
            Err(_) => PyString::new(py, ",").into_any(),
        };
        let types = PyDict::new(py);
        let value = attrs.call_method1("get", ("column_types",))?;
        if value.is_instance(&mapping)? {
            for item in value.call_method0("items")?.try_iter()? {
                let (name, kind): (Bound<'_, PyAny>, Bound<'_, PyAny>) = item?.extract()?;
                if let (Ok(name), Ok(kind)) = (name.cast::<PyString>(), kind.cast::<PyString>())
                    && super::column_type(&key(kind)?)
                {
                    types.set_item(name.str()?, kind.str()?)?;
                }
            }
        }
        found.push((
            node.getattr("relation")?,
            string(py, &parts.join("/"))?,
            delimiter,
            types,
        ));
    }
    Ok(found)
}

/// The bytes of the file `relative` inside `root`, opened component by component without
/// following a link; `OSError` for one that is not a regular file inside `root` or is larger
/// than `max_bytes`.
#[pyfunction]
pub(crate) fn seedfiles_read<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
    relative: &Bound<'py, PyString>,
    max_bytes: u64,
) -> PyResult<Bound<'py, pyo3::types::PyBytes>> {
    let relative_key = key(relative)?;
    let parts = match super::parts(&relative_key) {
        Ok(parts) => parts,
        Err(why) => return Err(refusal(py, &relative_key, &why)),
    };
    let root_path: PathBuf = root.extract()?;
    let file = open_file(py, root, &root_path, &parts)?;
    let larger = || {
        refused(
            py,
            &format!(
                "{relative_key} is larger than {} MB",
                max_bytes / (1024 * 1024)
            ),
        )
    };
    match py.detach(|| super::read_limited(file, max_bytes)) {
        Ok(Some(data)) => Ok(pyo3::types::PyBytes::new(py, &data)),
        Ok(None) => Err(larger()),
        Err(error) => Err(read_error(py, &error)),
    }
}

/// `SQL`'s quoted string for `value`, as a key.
fn literal(value: &str) -> String {
    format!("'{}'", value.replace('\'', "''"))
}

/// The seed of one entry of the mapping `load` is given.
struct Seed<'py> {
    name: Bound<'py, PyAny>,
    name_key: String,
    relation: Bound<'py, PyAny>,
    path: Bound<'py, PyString>,
    delimiter: String,
    types: Vec<(String, String)>,
}

fn seeds_of<'py>(seeds: &Bound<'py, PyAny>) -> PyResult<Vec<Seed<'py>>> {
    let mut found = Vec::new();
    for item in seeds.call_method0("items")?.try_iter()? {
        let (name, seed): (Bound<'py, PyAny>, Bound<'py, PyAny>) = item?.extract()?;
        let name_key = key(name.cast::<PyString>()?)?.into_owned();
        let delimiter = seed.getattr("delimiter")?.cast_into::<PyString>()?;
        let mut types = Vec::new();
        for item in seed
            .getattr("column_types")?
            .call_method0("items")?
            .try_iter()?
        {
            let (column, kind): (Bound<'_, PyString>, Bound<'_, PyString>) = item?.extract()?;
            types.push((key(&column)?.into_owned(), key(&kind)?.into_owned()));
        }
        types.sort();
        found.push(Seed {
            name,
            name_key,
            relation: seed.getattr("relation")?,
            path: seed.getattr("path")?.cast_into::<PyString>()?,
            delimiter: key(&delimiter)?.into_owned(),
            types,
        });
    }
    found.sort_by(|a, b| a.name_key.cmp(&b.name_key));
    Ok(found)
}

/// Runs `sql`, written as a key, on `connection`.
fn execute<'py>(
    py: Python<'py>,
    connection: &Bound<'py, PyAny>,
    sql: &str,
) -> PyResult<Bound<'py, PyAny>> {
    connection.call_method1("execute", (string(py, sql)?,))
}

/// `body`'s result, unless `cleanup` failed, whose error replaces it as Python's `finally` does.
fn finished<T>(body: PyResult<T>, cleanup: PyResult<()>) -> PyResult<T> {
    cleanup.and(body)
}

/// Reads `seeds` into tables of `schema` in the DuckDB connection `con`, which must not be locked
/// yet. Returns the table each seed was read into, by relation, and the reason each seed that
/// could not be read was left out. The connection never opens a file of the project: each file
/// is copied to a private directory and read there by a connection that may reach that directory
/// alone.
#[pyfunction]
#[pyo3(signature = (con, root, seeds, schema, memory_limit, directory, max_bytes, max_total))]
#[allow(clippy::too_many_arguments)]
pub(crate) fn seedfiles_load<'py>(
    py: Python<'py>,
    con: &Bound<'py, PyAny>,
    root: &Bound<'py, PyAny>,
    seeds: &Bound<'py, PyAny>,
    schema: &Bound<'py, PyString>,
    memory_limit: Option<&Bound<'py, PyString>>,
    directory: Option<&Bound<'py, PyAny>>,
    max_bytes: u64,
    max_total: u64,
) -> PyResult<(Bound<'py, PyDict>, Bound<'py, PyDict>)> {
    let duckdb = py.import("duckdb")?;
    let tables = PyDict::new(py);
    let skipped = PyDict::new(py);
    if !seeds.is_truthy()? {
        return Ok((tables, skipped));
    }
    let prefix = PyDict::new(py);
    prefix.set_item("prefix", "konstruct-seeds-")?;
    // A caller's directory is used only when it is a name (`directory or ...`): an empty one is
    // none, and would otherwise be the working directory.
    let given = match directory {
        Some(directory) if directory.is_truthy()? => Some(directory),
        _ => None,
    };
    let made = match given {
        Some(directory) => directory.clone(),
        None => py
            .import("tempfile")?
            .getattr("mkdtemp")?
            .call((), Some(&prefix))?,
    };
    let resolved = py
        .import("pathlib")?
        .getattr("Path")?
        .call1((made,))?
        .call_method0("resolve")?;
    let private: PathBuf = resolved.extract()?;
    if given.is_some() {
        // Only an empty directory is worked in, so that what is removed afterwards is what the
        // load made and nothing of the caller's.
        let mut entries = std::fs::read_dir(&private)
            .map_err(|error| crate::write::files::os_error(py, &error, &private))?;
        if entries.next().is_some() {
            return Err(refused(
                py,
                &format!("the directory {} is not empty", private.to_string_lossy()),
            ));
        }
    }
    let outcome = load_in(
        py,
        con,
        root,
        seeds,
        &duckdb,
        &private,
        schema,
        memory_limit,
        max_bytes,
        max_total,
        &tables,
        &skipped,
    );
    remove_made(&private, given.is_none());
    outcome.map(|()| (tables, skipped))
}

/// Removes what a load made in `private`: all of a directory the load made, else only the copies
/// and the database (with the files DuckDB keeps beside it), and the directory itself when that
/// leaves it empty.
fn remove_made(private: &Path, whole: bool) {
    if whole {
        let _ = std::fs::remove_dir_all(private);
        return;
    }
    let Ok(entries) = std::fs::read_dir(private) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().into_owned();
        let copy = name
            .strip_prefix('s')
            .and_then(|rest| rest.strip_suffix(".csv"));
        if copy.is_some_and(|number| number.bytes().all(|b| b.is_ascii_digit()))
            || name.starts_with(super::DATABASE)
        {
            let path = entry.path();
            let _ = std::fs::remove_file(&path).or_else(|_| std::fs::remove_dir_all(&path));
        }
    }
    let _ = std::fs::remove_dir(private);
}

#[allow(clippy::too_many_arguments)]
fn load_in<'py>(
    py: Python<'py>,
    con: &Bound<'py, PyAny>,
    root: &Bound<'py, PyAny>,
    seeds: &Bound<'py, PyAny>,
    duckdb: &Bound<'py, PyModule>,
    private: &Path,
    schema: &Bound<'py, PyString>,
    memory_limit: Option<&Bound<'py, PyString>>,
    max_bytes: u64,
    max_total: u64,
    tables: &Bound<'py, PyDict>,
    skipped: &Bound<'py, PyDict>,
) -> PyResult<()> {
    let shown = private.to_string_lossy().into_owned();
    if !super::plain_directory(&shown) {
        return Err(refused(
            py,
            &format!("the temporary directory {shown} has characters DuckDB reads as a pattern"),
        ));
    }
    let root_path: PathBuf = root.extract()?;
    let mut files = Vec::new();
    let mut copied = 0_u64;
    for (index, seed) in seeds_of(seeds)?.into_iter().enumerate() {
        let path_key = key(&seed.path)?;
        let opened = match super::parts(&path_key) {
            Err(why) => Err(refusal(py, &path_key, &why)),
            Ok(parts) => open_file(py, root, &root_path, &parts),
        };
        let file = match opened {
            Ok(file) => file,
            Err(error) if error.is_instance_of::<PyOSError>(py) => {
                skipped.set_item(&seed.name, error.value(py).str()?)?;
                continue;
            }
            Err(error) => return Err(error),
        };
        let to = private.join(format!("s{index}.csv"));
        let outcome = match py.detach(|| super::copy(file, &to, copied, max_bytes, max_total)) {
            Ok(outcome) => outcome,
            Err(super::CopyError::Read(error)) => {
                // As `os.read` failed: the seed is left out, with the reason.
                skipped.set_item(&seed.name, read_error(py, &error).value(py).str()?)?;
                continue;
            }
            Err(super::CopyError::Write(error)) => {
                return Err(crate::write::files::os_error(py, &error, &to));
            }
        };
        match outcome {
            Copied::Done(length) => copied += length,
            Copied::TooLarge => {
                skipped.set_item(
                    &seed.name,
                    string(
                        py,
                        &format!("{path_key} is larger than {} MB", max_bytes / (1024 * 1024)),
                    )?,
                )?;
                continue;
            }
            Copied::Total => {
                skipped.set_item(
                    &seed.name,
                    format!(
                        "the seeds together are larger than {} MB",
                        max_total / (1024 * 1024)
                    ),
                )?;
                continue;
            }
        }
        files.push((format!("s{index}"), seed, to));
    }
    let database = private.join(super::DATABASE);
    let database_text = database.to_string_lossy().into_owned();
    let reader = duckdb
        .getattr("connect")?
        .call1((database_text.as_str(),))?;
    let read = finished(
        read_copies(py, duckdb, &reader, private, memory_limit, &files, skipped),
        reader.call_method0("close").map(|_| ()),
    )?;
    if read.is_empty() {
        return Ok(());
    }
    execute(
        py,
        con,
        &format!(
            "ATTACH {} AS kp_seedfile (READ_ONLY)",
            literal(&database_text)
        ),
    )?;
    let schema_key = key(schema)?.into_owned();
    let body = (|| {
        execute(
            py,
            con,
            &format!("CREATE SCHEMA IF NOT EXISTS {schema_key}"),
        )?;
        for (table, relation) in &read {
            execute(
                py,
                con,
                &format!(
                    "CREATE TABLE {schema_key}.{table} AS SELECT * FROM kp_seedfile.main.{table}"
                ),
            )?;
            tables.set_item(relation, string(py, &format!("{schema_key}.{table}"))?)?;
        }
        Ok(())
    })();
    finished(body, execute(py, con, "DETACH kp_seedfile").map(|_| ()))
}

/// Creates a table of each copy in `reader`, which may reach the private directory alone, and
/// returns `(table, relation)` for each that DuckDB could read.
fn read_copies<'py>(
    py: Python<'py>,
    duckdb: &Bound<'py, PyModule>,
    reader: &Bound<'py, PyAny>,
    private: &Path,
    memory_limit: Option<&Bound<'py, PyString>>,
    files: &[(String, Seed<'py>, PathBuf)],
    skipped: &Bound<'py, PyDict>,
) -> PyResult<Vec<(String, Bound<'py, PyAny>)>> {
    if let Some(limit) = memory_limit {
        execute(
            py,
            reader,
            &format!("SET memory_limit = {}", literal(&key(limit)?)),
        )?;
    }
    let allowed = format!("{}/", private.to_string_lossy());
    execute(
        py,
        reader,
        &format!("SET allowed_directories = [{}]", literal(&allowed)),
    )?;
    for setting in [
        "enable_external_access",
        "autoinstall_known_extensions",
        "autoload_known_extensions",
    ] {
        execute(py, reader, &format!("SET {setting} = false"))?;
    }
    execute(py, reader, "SET lock_configuration = true")?;
    let error_class = duckdb.getattr("Error")?;
    let mut read = Vec::new();
    for (table, seed, copy) in files {
        let mut options = vec![
            "header = true".to_owned(),
            format!("delim = {}", literal(&seed.delimiter)),
        ];
        if !seed.types.is_empty() {
            let typed: Vec<String> = seed
                .types
                .iter()
                .map(|(column, kind)| format!("{}: {}", literal(column), literal(kind)))
                .collect();
            options.push(format!("types = {{{}}}", typed.join(", ")));
        }
        let sql = format!(
            "CREATE TABLE {table} AS SELECT * FROM read_csv({}, {})",
            literal(&copy.to_string_lossy()),
            options.join(", ")
        );
        match execute(py, reader, &sql) {
            Ok(_) => read.push((table.clone(), seed.relation.clone())),
            Err(error) if error.is_instance(py, &error_class) => {
                let message = error.value(py).str()?;
                let lines = message.call_method0("splitlines")?;
                let first = lines
                    .get_item(0)
                    .map_err(|_| PyIndexError::new_err("list index out of range"))?;
                skipped.set_item(&seed.relation, first)?;
            }
            Err(error) => return Err(error),
        }
    }
    Ok(read)
}

/// The name of the file the seeds are read into, in the private directory.
pub(crate) fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("SEEDFILES_DATABASE", super::DATABASE)
}

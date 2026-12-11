//! `konstruct._core.handshake_start`, `handshake_answer`, `handshake_finish` and the error they
//! raise, `HandshakeFailure`, whose arguments are the kind of refusal and what to do about it.
//!
//! Python reads the rows and writes the files this returns; the work is here, with the
//! interpreter's lock released. Nothing raises across the boundary but `HandshakeFailure`: a
//! panic in the core is caught and raised as the same, with the kind `internal`.

use std::collections::BTreeMap;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::Path;

use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use super::group::Limits;
use super::normalise::Normaliser;
use super::protocol::{self, Agreement, AnswerRequest, Rows, StartRequest, Stats};
use super::{Error, now, state, wire};

pyo3::create_exception!(
    _core,
    HandshakeFailure,
    PyException,
    "A handshake step that was refused. The arguments are the kind and what to do about it."
);

pub(crate) fn fail(error: &Error) -> PyErr {
    HandshakeFailure::new_err((error.code(), error.to_string()))
}

/// Runs `work` with the interpreter's lock released, turning a panic into a failure.
pub(crate) fn guarded<T: Send>(
    py: Python<'_>,
    work: impl FnOnce() -> Result<T, Error> + Send,
) -> PyResult<T> {
    py.detach(|| catch_unwind(AssertUnwindSafe(work)))
        .map_err(|_| {
            HandshakeFailure::new_err((
                "internal",
                "the handshake met a fault of its own and stopped; nothing was written",
            ))
        })?
        .map_err(|e| fail(&e))
}

fn stats(py: Python<'_>, stats: &Stats) -> PyResult<Py<PyDict>> {
    let dict = PyDict::new(py);
    dict.set_item("rows", stats.rows)?;
    dict.set_item("dropped", stats.dropped)?;
    dict.set_item("distinct", stats.distinct)?;
    dict.set_item("padded", stats.padded)?;
    Ok(dict.unbind())
}

fn agreement(py: Python<'_>, list: &[Agreement]) -> PyResult<Py<PyList>> {
    let out = PyList::empty(py);
    for item in list {
        let entry = PyDict::new(py);
        entry.set_item("name", &item.name)?;
        entry.set_item("status", item.status)?;
        out.append(entry)?;
    }
    Ok(out.unbind())
}

fn normaliser(spec: &str) -> PyResult<Normaliser> {
    Normaliser::parse(spec).map_err(|e| fail(&e))
}

/// The normalised form of one identifier, or None: what the handshake would hash.
#[pyfunction]
pub fn handshake_normalise(spec: &str, value: &str) -> PyResult<Option<String>> {
    Ok(normaliser(spec)?.apply(value))
}

/// The definitions a side states as SHA-256 digests of their normalised wording, by name. Each
/// fact is a name with its wordings (none when it is unset).
#[pyfunction]
pub fn handshake_definitions(facts: Vec<(String, Vec<String>)>) -> BTreeMap<String, String> {
    super::normalise::definition_digests(&facts)
}

/// Starts a handshake: the offer's text and the state file's, written new with mode 0600.
#[pyfunction]
#[pyo3(signature = (keys, *, entity, key, normaliser, state_path, sum_metric=None, definitions=None, pad=1000, min_overlap=10, valid_for=604_800, deadline=3600))]
#[allow(clippy::too_many_arguments)]
pub fn handshake_start(
    py: Python<'_>,
    keys: Vec<String>,
    entity: String,
    key: String,
    normaliser: &str,
    state_path: &str,
    sum_metric: Option<String>,
    definitions: Option<BTreeMap<String, String>>,
    pad: u64,
    min_overlap: u64,
    valid_for: u64,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let request = StartRequest {
        entity,
        key,
        normaliser: self::normaliser(normaliser)?,
        sum_metric,
        definitions: definitions.unwrap_or_default(),
        pad,
        min_overlap,
        valid_for,
    };
    let path = Path::new(state_path).to_owned();
    let started = guarded(py, move || {
        if path.exists() {
            // Fail before the work, not after it: create below still refuses a race.
            state::create(&path, "")?;
        }
        let rows = Rows { keys, values: None };
        let started = protocol::start(&request, &rows, &Limits::new(deadline), now())?;
        state::create(&path, &started.state)?;
        Ok(started)
    })?;
    let dict = PyDict::new(py);
    dict.set_item("offer", &started.offer)?;
    dict.set_item("id", &started.id)?;
    dict.set_item("created", started.created)?;
    dict.set_item("expires", started.expires)?;
    dict.set_item("stats", stats(py, &started.stats)?)?;
    Ok(dict.unbind())
}

/// Answers an offer file: the answer's text and the state file's.
#[pyfunction]
#[pyo3(signature = (offer_path, keys, *, state_path, values=None, normaliser=None, sum_metric=None, scale=0, definitions=None, pad=1000, min_overlap=10, deadline=3600))]
#[allow(clippy::too_many_arguments)]
pub fn handshake_answer(
    py: Python<'_>,
    offer_path: &str,
    keys: Vec<String>,
    state_path: &str,
    values: Option<Vec<i64>>,
    normaliser: Option<&str>,
    sum_metric: Option<String>,
    scale: u32,
    definitions: Option<BTreeMap<String, String>>,
    pad: u64,
    min_overlap: u64,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let request = AnswerRequest {
        normaliser: normaliser.map(self::normaliser).transpose()?,
        sum_metric,
        scale,
        definitions: definitions.unwrap_or_default(),
        pad,
        min_overlap,
    };
    let offer_path = Path::new(offer_path).to_owned();
    let state_path = Path::new(state_path).to_owned();
    let answered = guarded(py, move || {
        if state_path.exists() {
            state::create(&state_path, "")?;
        }
        let bytes = wire::read_file(&offer_path)?;
        let rows = Rows { keys, values };
        let answered = protocol::answer(&bytes, &request, &rows, &Limits::new(deadline), now())?;
        state::create(&state_path, &answered.state)?;
        Ok(answered)
    })?;
    let offer = &answered.offer;
    let dict = PyDict::new(py);
    dict.set_item("answer", &answered.answer)?;
    dict.set_item("stats", stats(py, &answered.stats)?)?;
    dict.set_item("agreement", agreement(py, &answered.agreement)?)?;
    dict.set_item("normaliser", &answered.normaliser)?;
    dict.set_item("offer_id", &offer.id)?;
    dict.set_item("entity", &offer.entity)?;
    dict.set_item("key", &offer.key)?;
    dict.set_item("expires", offer.expires)?;
    dict.set_item("offer_size", offer.points.len())?;
    dict.set_item("offer_min_overlap", offer.min_overlap)?;
    dict.set_item("offer_pad", offer.pad)?;
    dict.set_item("sum_requested", &offer.sum)?;
    Ok(dict.unbind())
}

/// What an offer file says, read before it is answered: who asks for what, and until when.
#[pyfunction]
pub fn handshake_peek(py: Python<'_>, path: &str) -> PyResult<Py<PyDict>> {
    let path = Path::new(path).to_owned();
    let offer = guarded(py, move || wire::Offer::parse(&wire::read_file(&path)?))?;
    let dict = PyDict::new(py);
    dict.set_item("id", &offer.id)?;
    dict.set_item("created", offer.created)?;
    dict.set_item("expires", offer.expires)?;
    dict.set_item("entity", &offer.entity)?;
    dict.set_item("key", &offer.key)?;
    dict.set_item("normaliser", &offer.normaliser)?;
    dict.set_item("sum", &offer.sum)?;
    dict.set_item("min_overlap", offer.min_overlap)?;
    dict.set_item("pad", offer.pad)?;
    dict.set_item("size", offer.points.len())?;
    dict.set_item("definitions", &offer.definitions)?;
    Ok(dict.unbind())
}

/// Reads the kind of a handshake file (`offer`, `answer` or `receipt`).
#[pyfunction]
pub fn handshake_kind(py: Python<'_>, path: &str) -> PyResult<String> {
    let path = Path::new(path).to_owned();
    guarded(py, move || wire::kind_of(&wire::read_file(&path)?))
}

/// Finishes with an answer (the starter) or a receipt (the answerer). The state is kept: the
/// caller writes the receipt first and then discards it, so a failed write loses nothing.
#[pyfunction]
#[pyo3(signature = (path, state_path, *, share=false, deadline=3600))]
pub fn handshake_finish(
    py: Python<'_>,
    path: &str,
    state_path: &str,
    share: bool,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let path = Path::new(path).to_owned();
    let state_path = Path::new(state_path).to_owned();
    enum Done {
        Starter(protocol::Finished),
        Answerer(protocol::Settled),
    }
    let done = guarded(py, move || {
        let bytes = wire::read_file(&path)?;
        let kind = wire::kind_of(&bytes)?;
        // One checked read refuses a missing, linked or open file before any work is done.
        let state_bytes = state::read_bytes(&state_path)?;
        let limits = Limits::new(deadline);
        let done = match kind.as_str() {
            "answer" => Done::Starter(protocol::finish_answer(
                &bytes,
                &state_bytes,
                share,
                &limits,
                now(),
            )?),
            "receipt" => Done::Answerer(protocol::finish_receipt(
                &bytes,
                &state_bytes,
                &limits,
                now(),
            )?),
            other => {
                return Err(Error::Malformed(format!(
                    "a handshake {other} is not finished: finish takes an answer or a receipt"
                )));
            }
        };
        Ok(done)
    })?;
    let dict = PyDict::new(py);
    match done {
        Done::Starter(f) => {
            dict.set_item("role", "starter")?;
            dict.set_item("count", f.count)?;
            dict.set_item("threshold", f.threshold)?;
            dict.set_item("my_size", f.my_size)?;
            dict.set_item("their_size", f.their_size)?;
            dict.set_item("metric", f.metric)?;
            dict.set_item("receipt", f.receipt)?;
            dict.set_item("agreement", agreement(py, &f.agreement)?)?;
        }
        Done::Answerer(s) => {
            dict.set_item("role", "answerer")?;
            dict.set_item("count", s.count)?;
            dict.set_item("threshold", s.threshold)?;
            dict.set_item("sum", s.sum)?;
            dict.set_item("scale", s.scale)?;
            dict.set_item("metric", s.metric)?;
        }
    }
    Ok(dict.unbind())
}

/// Removes a state file, overwriting it first: a handshake given up.
#[pyfunction]
pub fn handshake_discard(py: Python<'_>, state_path: &str) -> PyResult<()> {
    let path = Path::new(state_path).to_owned();
    guarded(py, move || state::destroy(&path))
}

/// The limits the files are read with, for the docs and the tests to quote.
pub fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("HANDSHAKE_MAX_SET", super::MAX_SET)?;
    module.add("HANDSHAKE_MAX_VALIDITY", super::MAX_VALIDITY)?;
    module.add("HANDSHAKE_MAX_FILE_BYTES", super::MAX_FILE_BYTES)?;
    module.add("HANDSHAKE_MAX_SUM", super::elgamal::MAX_SUM)?;
    module.add("HANDSHAKE_FORMAT_VERSION", wire::FORMAT_VERSION)?;
    module.add(
        "HandshakeFailure",
        module.py().get_type::<HandshakeFailure>(),
    )
}

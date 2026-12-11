//! `konstruct._core.pledge_*`: the steps of a pledge check for `konstruct.analysis.pledge`, which
//! reads the schedule's columns and writes the files these return. Refusals are raised as the
//! handshake's `HandshakeFailure`, whose arguments are the kind and what to do about it.

use std::path::Path;

use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};

use super::files;
use super::normalise::{AssetKind, KeyKind, normalise};
use super::protocol::{self, AnswerRequest, OfferRequest, Source};
use super::schedule::{self, Checked, Kinds, Schedule};
use super::wire;
use crate::handshake::group::{Deadline, Limits};
use crate::handshake::python::{fail, guarded};
use crate::handshake::{Error, MAX_FILE_BYTES, hex, now, state, unhex};

/// Creates a state file as the handshake does, with a refusal that names a pledge check.
fn create(path: &Path, text: &str) -> Result<(), Error> {
    state::create(path, text).map_err(|e| match e {
        Error::State(m) => Error::State(m.replace("a handshake may", "a pledge check may")),
        other => other,
    })
}

fn schedule(
    specs: Vec<String>,
    fields: Vec<Vec<Vec<String>>>,
    rows: usize,
    kind: Option<String>,
    kinds: Option<Vec<String>>,
    advanced: Option<Vec<i64>>,
) -> PyResult<Schedule> {
    let specs = specs
        .iter()
        .map(|name| {
            KeyKind::parse(name).ok_or_else(|| {
                fail(&Error::Input(format!(
                    "unknown kind of key {name:?} (expected {})",
                    KeyKind::ALL.map(KeyKind::name).join(", ")
                )))
            })
        })
        .collect::<PyResult<Vec<_>>>()?;
    let kinds = match (kind, kinds) {
        (Some(_), Some(_)) => {
            return Err(fail(&Error::Input(
                "give the kind of asset by --kind or by --kind-column, not both".into(),
            )));
        }
        (Some(kind), None) => Kinds::One(AssetKind::parse(&kind).ok_or_else(|| {
            fail(&Error::Input(format!(
                "unknown kind of asset {kind:?} (expected vehicle, invoice, equipment or other)"
            )))
        })?),
        (None, Some(kinds)) => Kinds::PerRow(kinds),
        (None, None) => Kinds::Any,
    };
    Ok(Schedule {
        specs,
        fields,
        kinds,
        advanced,
        rows,
    })
}

fn checked(py: Python<'_>, checked: &Checked) -> PyResult<Py<PyDict>> {
    let finding = |f: &schedule::Finding| -> PyResult<Py<PyDict>> {
        let d = PyDict::new(py);
        d.set_item("row", f.row)?;
        d.set_item("key", f.key.map(KeyKind::name))?;
        d.set_item("code", f.code)?;
        d.set_item("reason", &f.reason)?;
        Ok(d.unbind())
    };
    let dict = PyDict::new(py);
    dict.set_item("rows", checked.rows)?;
    dict.set_item("assets", checked.assets.len())?;
    dict.set_item("keyless", checked.keyless)?;
    dict.set_item("keys", &checked.keys)?;
    dict.set_item("kinds", &checked.kinds)?;
    dict.set_item("problems", &checked.problems)?;
    dict.set_item("advanced", checked.advanced)?;
    dict.set_item("refused_total", checked.refused_total)?;
    dict.set_item("warnings_total", checked.warnings_total)?;
    dict.set_item("duplicates_total", checked.duplicates_total)?;
    let refused = PyList::empty(py);
    for f in &checked.refused {
        refused.append(finding(f)?)?;
    }
    dict.set_item("refused", refused)?;
    let warnings = PyList::empty(py);
    for f in &checked.warnings {
        warnings.append(finding(f)?)?;
    }
    dict.set_item("warnings", warnings)?;
    let duplicates = PyList::empty(py);
    for d in &checked.duplicates {
        let item = PyDict::new(py);
        item.set_item("row", d.row)?;
        item.set_item("first", d.first)?;
        item.set_item("key", d.key.name())?;
        duplicates.append(item)?;
    }
    dict.set_item("duplicates", duplicates)?;
    Ok(dict.unbind())
}

fn names(kinds: &[KeyKind]) -> Vec<&'static str> {
    kinds.iter().map(|k| k.name()).collect()
}

/// 32 bytes written as 64 hexadecimal digits, or an input error naming `what`.
fn bytes32(text: &str, what: &str) -> PyResult<[u8; 32]> {
    unhex(&text.to_ascii_lowercase(), 32, what)
        .ok()
        .and_then(|b| <[u8; 32]>::try_from(b.as_slice()).ok())
        .ok_or_else(|| fail(&Error::Input(format!("{what} is 64 hexadecimal digits"))))
}

/// A pledge file's bytes: a regular file, not a link, device or pipe, at most `cap` bytes.
fn read(path: &Path, cap: u64, deadline: u64) -> Result<Vec<u8>, Error> {
    files::read(path, cap, &Deadline::after(deadline))
}

/// A schedule file's bytes and their SHA-256 (hexadecimal), read once: the surface reads the
/// columns from these bytes and commits to the digest, so the file committed to is the file read.
/// The file must be a regular file, not a link, a device or a pipe.
#[pyfunction]
#[pyo3(signature = (path, *, deadline=3600))]
pub fn pledge_read(py: Python<'_>, path: &str, deadline: u64) -> PyResult<(Py<PyBytes>, String)> {
    let path = Path::new(path).to_owned();
    let (bytes, digest) = guarded(py, move || {
        files::schedule(&path, &Deadline::after(deadline))
    })?;
    Ok((PyBytes::new(py, &bytes).unbind(), hex(&digest)))
}

/// The key one asset's fields make for a kind of key, and why not: `(key, problem, warning)`,
/// where `key` is the normalised fields joined by a NUL.
#[pyfunction]
pub fn pledge_normalise(
    kind: &str,
    fields: Vec<String>,
) -> PyResult<(Option<String>, Option<String>, Option<String>)> {
    let kind = KeyKind::parse(kind)
        .ok_or_else(|| fail(&Error::Input(format!("unknown kind of key {kind:?}"))))?;
    if fields.len() != kind.fields().len() {
        return Err(fail(&Error::Input(format!(
            "the key {} takes {} fields",
            kind.name(),
            kind.fields().len()
        ))));
    }
    let refs: Vec<&str> = fields.iter().map(String::as_str).collect();
    Ok(match normalise(kind, &refs) {
        Ok(n) => (Some(n.fields), None, n.warning.map(|w| w.to_string())),
        Err(problem) => (None, Some(problem.to_string()), None),
    })
}

/// What a schedule holds and what is wrong with it, read locally: nothing is written or sent.
#[pyfunction]
#[pyo3(signature = (specs, fields, rows, *, kind=None, kinds=None, advanced=None))]
pub fn pledge_check(
    py: Python<'_>,
    specs: Vec<String>,
    fields: Vec<Vec<Vec<String>>>,
    rows: usize,
    kind: Option<String>,
    kinds: Option<Vec<String>>,
    advanced: Option<Vec<i64>>,
) -> PyResult<Py<PyDict>> {
    let schedule = schedule(specs, fields, rows, kind, kinds, advanced)?;
    let found = guarded(py, move || schedule::check(&schedule))?;
    checked(py, &found)
}

/// Makes an offer: its text, and the state file, written new with mode 0600.
#[pyfunction]
#[pyo3(signature = (digest, binding, specs, fields, rows, *, state_path, seed, kind=None, kinds=None, advanced=None, borrower=None, facility=None, sum=true, reveal=false, scale=2, pad=100, min_overlap=1, valid_for=604_800, deadline=3600))]
#[allow(clippy::too_many_arguments)]
pub fn pledge_offer(
    py: Python<'_>,
    digest: &str,
    binding: String,
    specs: Vec<String>,
    fields: Vec<Vec<Vec<String>>>,
    rows: usize,
    state_path: &str,
    seed: Vec<u8>,
    kind: Option<String>,
    kinds: Option<Vec<String>>,
    advanced: Option<Vec<i64>>,
    borrower: Option<String>,
    facility: Option<String>,
    sum: bool,
    reveal: bool,
    scale: u32,
    pad: u64,
    min_overlap: u64,
    valid_for: u64,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let digest = bytes32(digest, "the schedule's digest")?;
    let schedule = schedule(specs, fields, rows, kind, kinds, advanced)?;
    let starter_key = crate::proof::sign::public_key(&seed)
        .map_err(|e| fail(&Error::Input(format!("the signing key: {e}"))))?;
    let request = OfferRequest {
        borrower,
        facility,
        sum,
        reveal,
        scale,
        pad,
        min_overlap,
        valid_for,
        starter_key,
    };
    let path = Path::new(state_path).to_owned();
    let offered = guarded(py, move || {
        if path.exists() {
            // Fail before the work, not after it: create below still refuses a race.
            create(&path, "")?;
        }
        let source = Source {
            digest: &digest,
            binding: &binding,
        };
        let offered = protocol::offer(&request, &schedule, source, &Limits::new(deadline), now())?;
        create(&path, &offered.state)?;
        Ok(offered)
    })?;
    let dict = PyDict::new(py);
    dict.set_item("offer", &offered.offer)?;
    dict.set_item("id", &offered.id)?;
    dict.set_item("expires", offered.expires)?;
    dict.set_item("keys", offered.keys)?;
    dict.set_item("points", offered.points)?;
    dict.set_item("commitment", &offered.commitment)?;
    dict.set_item("opening", &offered.opening)?;
    dict.set_item("starter_key", hex(&starter_key))?;
    dict.set_item("schedule", checked(py, &offered.checked)?)?;
    Ok(dict.unbind())
}

/// What an offer file says, read before it is answered.
#[pyfunction]
#[pyo3(signature = (path, *, deadline=3600))]
pub fn pledge_peek(py: Python<'_>, path: &str, deadline: u64) -> PyResult<Py<PyDict>> {
    let path = Path::new(path).to_owned();
    let offer = guarded(py, move || {
        wire::Offer::parse(&read(&path, MAX_FILE_BYTES, deadline)?)
    })?;
    let dict = PyDict::new(py);
    dict.set_item("id", &offer.id)?;
    dict.set_item("created", offer.created)?;
    dict.set_item("expires", offer.expires)?;
    dict.set_item("borrower", &offer.borrower)?;
    dict.set_item("facility", &offer.facility)?;
    dict.set_item("kinds", names(&offer.kinds))?;
    dict.set_item("sum", offer.sum)?;
    dict.set_item("reveal_matches", offer.reveal)?;
    dict.set_item("min_overlap", offer.min_overlap)?;
    dict.set_item("pad", offer.pad)?;
    dict.set_item("starter_key", hex(&offer.starter_key))?;
    dict.set_item("size", offer.points.len())?;
    Ok(dict.unbind())
}

/// Reads the kind of a pledge file (`offer`, `answer` or `receipt`).
#[pyfunction]
#[pyo3(signature = (path, *, deadline=3600))]
pub fn pledge_kind(py: Python<'_>, path: &str, deadline: u64) -> PyResult<String> {
    let path = Path::new(path).to_owned();
    guarded(py, move || {
        wire::kind_of(&read(&path, MAX_FILE_BYTES, deadline)?)
    })
}

/// Answers an offer file with a schedule: the answer's text and the state file's.
#[pyfunction]
#[pyo3(signature = (offer_path, digest, binding, specs, fields, rows, *, state_path, kind=None, kinds=None, advanced=None, facility=None, reveal=false, scale=None, pad=100, min_overlap=1, deadline=3600))]
#[allow(clippy::too_many_arguments)]
pub fn pledge_answer(
    py: Python<'_>,
    offer_path: &str,
    digest: &str,
    binding: String,
    specs: Vec<String>,
    fields: Vec<Vec<Vec<String>>>,
    rows: usize,
    state_path: &str,
    kind: Option<String>,
    kinds: Option<Vec<String>>,
    advanced: Option<Vec<i64>>,
    facility: Option<String>,
    reveal: bool,
    scale: Option<u32>,
    pad: u64,
    min_overlap: u64,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let digest = bytes32(digest, "the schedule's digest")?;
    let schedule = schedule(specs, fields, rows, kind, kinds, advanced)?;
    let request = AnswerRequest {
        facility,
        reveal,
        scale,
        pad,
        min_overlap,
    };
    let offer_path = Path::new(offer_path).to_owned();
    let state_path = Path::new(state_path).to_owned();
    let answered = guarded(py, move || {
        if state_path.exists() {
            create(&state_path, "")?;
        }
        let bytes = read(&offer_path, MAX_FILE_BYTES, deadline)?;
        let source = Source {
            digest: &digest,
            binding: &binding,
        };
        let answered = protocol::answer(
            &bytes,
            &request,
            &schedule,
            source,
            &Limits::new(deadline),
            now(),
        )?;
        create(&state_path, &answered.state)?;
        Ok(answered)
    })?;
    let offer = &answered.offer;
    let dict = PyDict::new(py);
    dict.set_item("answer", &answered.answer)?;
    dict.set_item("schedule", checked(py, &answered.checked)?)?;
    dict.set_item("kinds", names(&answered.kinds))?;
    dict.set_item("assets", answered.assets)?;
    dict.set_item("padded", answered.padded)?;
    dict.set_item("sum", answered.sum)?;
    dict.set_item("reveal_matches", answered.reveal)?;
    dict.set_item("commitment", &answered.commitment)?;
    dict.set_item("opening", &answered.opening)?;
    dict.set_item("offer_id", &offer.id)?;
    dict.set_item("offer_kinds", names(&offer.kinds))?;
    dict.set_item("offer_size", offer.points.len())?;
    dict.set_item("offer_sum", offer.sum)?;
    dict.set_item("offer_reveal", offer.reveal)?;
    dict.set_item("borrower", &offer.borrower)?;
    dict.set_item("starter_facility", &offer.facility)?;
    dict.set_item("expires", offer.expires)?;
    Ok(dict.unbind())
}

/// Finishes with an answer (the starter) or a receipt (the answerer). The state is kept: the
/// caller writes the receipt first and then discards it, so a failed write loses nothing. `seed`
/// is the 32-byte ed25519 key the receipt is signed with; without it no receipt is made.
#[pyfunction]
#[pyo3(signature = (path, state_path, *, seed=None, deadline=3600))]
pub fn pledge_finish(
    py: Python<'_>,
    path: &str,
    state_path: &str,
    seed: Option<Vec<u8>>,
    deadline: u64,
) -> PyResult<Py<PyDict>> {
    let path = Path::new(path).to_owned();
    let state_path = Path::new(state_path).to_owned();
    enum Done {
        Starter(protocol::Finished),
        Answerer(protocol::Settled),
    }
    let done = guarded(py, move || {
        let bytes = read(&path, MAX_FILE_BYTES, deadline)?;
        let kind = wire::kind_of(&bytes)?;
        let state_bytes = state::read_bytes_capped(&state_path, super::state::MAX_STATE_BYTES)?;
        let limits = Limits::new(deadline);
        let seed = seed.as_deref();
        Ok(match kind.as_str() {
            "answer" => Done::Starter(protocol::finish_answer(
                &bytes,
                &state_bytes,
                seed,
                &limits,
                now(),
            )?),
            "receipt" => Done::Answerer(protocol::finish_receipt(
                &bytes,
                &state_bytes,
                seed,
                &limits,
                now(),
            )?),
            other => {
                return Err(Error::Malformed(format!(
                    "a pledge {other} is not finished: finish takes an answer or a receipt"
                )));
            }
        })
    })?;
    let dict = PyDict::new(py);
    match done {
        Done::Starter(f) => {
            dict.set_item("role", "starter")?;
            dict.set_item("count", f.count)?;
            dict.set_item("threshold", f.threshold)?;
            dict.set_item("by_kind", &f.by_kind)?;
            dict.set_item("kinds", names(&f.kinds))?;
            dict.set_item("my_points", f.my_points)?;
            dict.set_item("their_assets", f.their_assets)?;
            dict.set_item("answerer_facility", &f.answerer_facility)?;
            dict.set_item("reveal_asked", f.reveal_asked)?;
            dict.set_item("reveal_given", f.reveal_given)?;
            match &f.shared {
                Some(rows) => {
                    let list = PyList::empty(py);
                    for row in rows {
                        let item = PyDict::new(py);
                        item.set_item("row", row.row)?;
                        item.set_item("kinds", names(&row.kinds))?;
                        list.append(item)?;
                    }
                    dict.set_item("shared", list)?;
                }
                None => dict.set_item("shared", py.None())?,
            }
            dict.set_item("exposure", f.exposure)?;
            dict.set_item("scale", f.scale)?;
            dict.set_item("sum_sent", f.sum_sent)?;
            dict.set_item("receipt", f.receipt)?;
            dict.set_item("receipt_id", f.receipt_id)?;
            dict.set_item("public_key", f.public_key)?;
        }
        Done::Answerer(s) => {
            dict.set_item("role", "answerer")?;
            dict.set_item("count", s.count)?;
            dict.set_item("threshold", s.threshold)?;
            dict.set_item("by_kind", &s.by_kind)?;
            dict.set_item("exposure", s.exposure)?;
            dict.set_item("scale", s.scale)?;
            dict.set_item("sum_sent", s.sum_sent)?;
            dict.set_item("reveal_given", s.reveal)?;
            dict.set_item("starter_count", s.starter_count)?;
            dict.set_item("starter_key", s.starter_key)?;
            dict.set_item("receipt_id", s.receipt_id)?;
            dict.set_item("receipt", s.countersigned)?;
        }
    }
    Ok(dict.unbind())
}

/// Checks a receipt file without either schedule, and that the key pinned for each role (64
/// hexadecimal digits) signed as that role.
#[pyfunction]
#[pyo3(signature = (path, *, starter_key=None, answerer_key=None))]
pub fn pledge_verify(
    py: Python<'_>,
    path: &str,
    starter_key: Option<String>,
    answerer_key: Option<String>,
) -> PyResult<Py<PyDict>> {
    let starter = starter_key
        .map(|k| bytes32(&k, "the starter's public key"))
        .transpose()?;
    let answerer = answerer_key
        .map(|k| bytes32(&k, "the answerer's public key"))
        .transpose()?;
    let path = Path::new(path).to_owned();
    let found = guarded(py, move || {
        let bytes = read(&path, wire::MAX_RECEIPT_BYTES, 60)?;
        Ok(protocol::verify(
            &bytes,
            starter.as_ref(),
            answerer.as_ref(),
        ))
    })?;
    let dict = PyDict::new(py);
    dict.set_item("ok", found.ok)?;
    let checks = PyList::empty(py);
    for c in &found.checks {
        let item = PyDict::new(py);
        item.set_item("name", &c.name)?;
        item.set_item("ok", c.ok)?;
        item.set_item("message", &c.message)?;
        checks.append(item)?;
    }
    dict.set_item("checks", checks)?;
    if let Some(r) = &found.receipt {
        let receipt = PyDict::new(py);
        receipt.set_item("id", &r.id)?;
        receipt.set_item("offer", &r.offer)?;
        receipt.set_item("starter_key", hex(&r.starter_key))?;
        receipt.set_item("created", r.created)?;
        receipt.set_item("borrower", &r.borrower)?;
        receipt.set_item("starter_facility", &r.starter_facility)?;
        receipt.set_item("answerer_facility", &r.answerer_facility)?;
        receipt.set_item("kinds", names(&r.kinds))?;
        receipt.set_item("threshold", r.threshold)?;
        receipt.set_item("withheld", r.withheld)?;
        receipt.set_item("count", r.count)?;
        receipt.set_item("by_kind", &r.by_kind)?;
        receipt.set_item("reveal_matches", r.reveal)?;
        receipt.set_item("starter_count", r.starter_count)?;
        receipt.set_item("starter_commitment", &r.starter_commitment)?;
        receipt.set_item("answerer_commitment", &r.answerer_commitment)?;
        receipt.set_item("sum", r.sum.is_some())?;
        let signers = PyList::empty(py);
        for s in &r.signatures {
            let item = PyDict::new(py);
            item.set_item("role", &s.role)?;
            item.set_item("public_key", hex(&s.public))?;
            signers.append(item)?;
        }
        receipt.set_item("signatures", signers)?;
        dict.set_item("receipt", receipt)?;
    } else {
        dict.set_item("receipt", py.None())?;
    }
    Ok(dict.unbind())
}

/// Whether `opening` opens `commitment`, made by `role` (`starter` or `answerer`) in the check of
/// the offer `offer`, to the schedule whose bytes have `digest`, read as `binding` says.
#[pyfunction]
pub fn pledge_opens(
    commitment: &str,
    opening: &str,
    role: &str,
    offer: &str,
    digest: &str,
    binding: &str,
) -> PyResult<bool> {
    let digest = bytes32(digest, "the schedule's digest")?;
    protocol::opens(
        &commitment.to_ascii_lowercase(),
        &opening.to_ascii_lowercase(),
        role,
        offer,
        Source {
            digest: &digest,
            binding,
        },
    )
    .map_err(|e| fail(&e))
}

/// The kinds of key and their fields, and the file format's version, for the surface to name.
pub fn add_constants(module: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = module.py();
    let kinds = PyDict::new(py);
    for kind in KeyKind::ALL {
        kinds.set_item(kind.name(), kind.fields().to_vec())?;
    }
    module.add("PLEDGE_KEY_FIELDS", kinds)?;
    module.add("PLEDGE_FORMAT_VERSION", wire::FORMAT_VERSION)?;
    module.add("PLEDGE_MAX_RECEIPT_BYTES", wire::MAX_RECEIPT_BYTES)?;
    module.add("PLEDGE_MAX_LISTED", schedule::MAX_LISTED)
}

//! The local state of a handshake in progress: the secret scalar or key that only this side
//! knows, in a file the user names.
//!
//! The file is created new (a pending handshake's secret is never overwritten), readable by its
//! owner alone, refused when anyone else can read it, and overwritten with zeros and removed when
//! the handshake finishes.

use std::collections::BTreeMap;
use std::io::Write as _;
use std::path::Path;

use curve25519_dalek::scalar::Scalar;
use zeroize::Zeroizing;

use super::wire::{Doc, FORMAT, FORMAT_VERSION};
use super::{Error, hex, unhex};

const MAX_STATE_BYTES: u64 = 64 * 1024;

/// Which side of the handshake a state belongs to.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    Starter,
    Answerer,
}

/// What a side must remember between its steps.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct State {
    pub role: Role,
    pub offer: String,
    /// The digest of the offer file as sent (starter) or as read (answerer).
    pub offer_digest: String,
    /// The digest of the answer file, kept by the answerer for the receipt to name.
    pub answer_digest: Option<String>,
    pub expires: u64,
    /// The starter's blinding scalar, or the answerer's decryption key.
    pub secret: Zeroizing<Scalar>,
    pub min_overlap: u64,
    /// How many points the offer holds.
    pub sent: u64,
    pub sum_metric: Option<String>,
    pub scale: u32,
    pub definitions: BTreeMap<String, String>,
}

impl State {
    pub fn to_text(&self) -> Zeroizing<String> {
        let mut definitions = String::from("{");
        for (i, (k, v)) in self.definitions.iter().enumerate() {
            if i > 0 {
                definitions.push_str(", ");
            }
            definitions.push_str(&format!("{k:?}: {v:?}"));
        }
        definitions.push('}');
        let text = |s: &str| serde_json::to_string(s).unwrap_or_default();
        let secret = Zeroizing::new(hex(self.secret.as_bytes()));
        let secret = Zeroizing::new(text(&secret));
        Zeroizing::new(format!(
            "{{\n  \"format\": {},\n  \"format_version\": {FORMAT_VERSION},\n  \"kind\": \"state\",\n  \
             \"role\": {},\n  \"offer\": {},\n  \"offer_digest\": {},\n  \"answer_digest\": {},\n  \
             \"expires\": {},\n  \"secret\": {},\n  \"min_overlap\": {},\n  \"sent\": {},\n  \
             \"sum_metric\": {},\n  \"scale\": {},\n  \"definitions\": {}\n}}\n",
            text(FORMAT),
            text(match self.role {
                Role::Starter => "starter",
                Role::Answerer => "answerer",
            }),
            text(&self.offer),
            text(&self.offer_digest),
            self.answer_digest.as_deref().map_or("null".into(), text),
            self.expires,
            *secret,
            self.min_overlap,
            self.sent,
            self.sum_metric.as_deref().map_or("null".into(), text),
            self.scale,
            definitions,
        ))
    }

    /// # Errors
    ///
    /// [`Error::State`] when the text is not a state this version wrote.
    pub fn parse(bytes: &[u8]) -> Result<Self, Error> {
        let bad = |e: Error| Error::State(format!("the state file is not usable: {e}"));
        let mut doc = Doc::expect(bytes, "state").map_err(bad)?;
        // Taken out of the document, so that the one copy of it the parser made is cleared.
        let secret_text = match doc.map.remove("secret") {
            Some(serde_json::Value::String(s)) => Zeroizing::new(s),
            _ => {
                return Err(bad(Error::Malformed(
                    "\"secret\" is missing or not text".into(),
                )));
            }
        };
        let role = match doc.raw_text("role").map_err(bad)? {
            "starter" => Role::Starter,
            "answerer" => Role::Answerer,
            _ => return Err(Error::State("the state file names no role".into())),
        };
        let raw = Zeroizing::new(unhex(&secret_text, 32, "secret").map_err(bad)?);
        let mut bytes = Zeroizing::new([0u8; 32]);
        bytes.copy_from_slice(&raw);
        let secret = Option::<Scalar>::from(Scalar::from_canonical_bytes(*bytes))
            .ok_or_else(|| Error::State("the state's secret is not a scalar".into()))?;
        Ok(State {
            role,
            offer: doc.id("offer").map_err(bad)?,
            offer_digest: doc.digest("offer_digest").map_err(bad)?,
            answer_digest: match doc.map.get("answer_digest") {
                None | Some(serde_json::Value::Null) => None,
                Some(_) => Some(doc.digest("answer_digest").map_err(bad)?),
            },
            expires: doc.number("expires").map_err(bad)?,
            secret: Zeroizing::new(secret),
            min_overlap: doc.number("min_overlap").map_err(bad)?,
            sent: doc.number("sent").map_err(bad)?,
            sum_metric: doc.optional_text("sum_metric").map_err(bad)?,
            scale: u32::try_from(doc.number("scale").map_err(bad)?)
                .map_err(|_| Error::State("the state's scale is too large".into()))?,
            definitions: doc.definitions().map_err(bad)?,
        })
    }
}

/// Creates the state file, which must not exist, readable by its owner only.
///
/// # Errors
///
/// [`Error::State`] when a file is there already (a handshake may be pending) and
/// [`Error::Io`] for anything else.
pub fn create(path: &Path, text: &str) -> Result<(), Error> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt as _;
        options.mode(0o600);
    }
    let mut file = options.open(path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::AlreadyExists {
            Error::State(format!(
                "{} exists: a handshake may be pending there; finish it, or remove the file to \
                 give it up, or name another state file",
                path.display()
            ))
        } else {
            Error::Io(format!("cannot create {}: {e}", path.display()))
        }
    })?;
    file.write_all(text.as_bytes())
        .and_then(|()| file.sync_all())
        .map_err(|e| {
            let _ = std::fs::remove_file(path);
            Error::Io(format!("cannot write {}: {e}", path.display()))
        })
}

/// Opens a state file without following a link, so the file checked is the file read.
fn open(path: &Path, write: bool) -> Result<std::fs::File, Error> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true).write(write);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt as _;
        // O_NONBLOCK so that a named pipe opens at once and the type check below refuses it; a
        // regular file reads the same either way.
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    options.open(path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            Error::State(format!(
                "no state file at {}: this handshake was finished, was started elsewhere, or \
                 needs --state to name its file",
                path.display()
            ))
        } else {
            Error::State(format!(
                "cannot open {} (it must be a regular file, not a link): {e}",
                path.display()
            ))
        }
    })
}

/// The bytes of a state file, read through one descriptor that was checked: a regular file, not
/// readable by anyone but its owner, and small.
pub fn read_bytes(path: &Path) -> Result<Zeroizing<Vec<u8>>, Error> {
    read_bytes_capped(path, MAX_STATE_BYTES)
}

/// As [`read_bytes`], for a state file of at most `cap` bytes (a pledge's state holds the order of
/// its offer, so it can be larger).
pub fn read_bytes_capped(path: &Path, cap: u64) -> Result<Zeroizing<Vec<u8>>, Error> {
    use std::io::Read as _;
    let file = open(path, false)?;
    let meta = file
        .metadata()
        .map_err(|e| Error::Io(format!("cannot read {}: {e}", path.display())))?;
    if !meta.is_file() {
        return Err(Error::State(format!(
            "{} is not a regular file",
            path.display()
        )));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt as _;
        if meta.permissions().mode() & 0o077 != 0 {
            return Err(Error::State(format!(
                "{} can be read by others; it holds a secret, so run chmod 600 on it or start \
                 again",
                path.display()
            )));
        }
    }
    if meta.len() > cap {
        return Err(Error::TooLarge(format!(
            "{} is larger than a state file",
            path.display()
        )));
    }
    let mut bytes = Zeroizing::new(Vec::with_capacity(meta.len() as usize));
    file.take(cap + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| Error::Io(format!("cannot read {}: {e}", path.display())))?;
    if bytes.len() as u64 > cap {
        return Err(Error::TooLarge(format!(
            "{} is larger than a state file",
            path.display()
        )));
    }
    Ok(bytes)
}

/// Reads and parses a state file.
pub fn read(path: &Path) -> Result<State, Error> {
    State::parse(&read_bytes(path)?)
}

/// Overwrites the file with zeros and removes it: the secret goes with the handshake. The file is
/// opened once, without following a link, and checked, so what is overwritten is what was read.
pub fn destroy(path: &Path) -> Result<(), Error> {
    let mut file = open(path, true)?;
    let meta = file
        .metadata()
        .map_err(|e| Error::Io(format!("cannot remove {}: {e}", path.display())))?;
    if !meta.is_file() {
        return Err(Error::State(format!(
            "{} is not a regular file",
            path.display()
        )));
    }
    let _ = file.write_all(&vec![0u8; usize::try_from(meta.len()).unwrap_or(0)]);
    let _ = file.sync_all();
    std::fs::remove_file(path)
        .map_err(|e| Error::Io(format!("cannot remove {}: {e}", path.display())))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample() -> State {
        State {
            role: Role::Starter,
            offer: "00".repeat(16),
            offer_digest: "11".repeat(32),
            answer_digest: None,
            expires: 99,
            secret: super::super::random::scalar().unwrap(),
            min_overlap: 10,
            sent: 1000,
            sum_metric: Some("revenue".into()),
            scale: 2,
            definitions: BTreeMap::from([("metric.unit".into(), "22".repeat(32))]),
        }
    }

    fn scratch(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("hs-state-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn a_state_round_trips() {
        let s = sample();
        assert_eq!(State::parse(s.to_text().as_bytes()).unwrap(), s);
        let answerer = State {
            role: Role::Answerer,
            answer_digest: Some("33".repeat(32)),
            ..s
        };
        assert_eq!(
            State::parse(answerer.to_text().as_bytes()).unwrap(),
            answerer
        );
    }

    #[test]
    fn a_secret_that_is_not_a_scalar_is_refused() {
        let s = sample();
        let bad = s
            .to_text()
            .replace(&hex(s.secret.as_bytes()), &"ff".repeat(32));
        assert!(matches!(State::parse(bad.as_bytes()), Err(Error::State(_))));
    }

    #[cfg(unix)]
    #[test]
    fn the_file_is_private_new_and_destroyed() {
        use std::os::unix::fs::PermissionsExt as _;
        let dir = scratch("private");
        let path = dir.join("s.state");
        let state = sample();
        create(&path, &state.to_text()).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
        assert!(
            matches!(create(&path, "x"), Err(Error::State(_))),
            "never overwritten"
        );
        assert_eq!(read(&path).unwrap(), state);
        destroy(&path).unwrap();
        assert!(!path.exists());
        assert!(matches!(read(&path), Err(Error::State(_))));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn a_state_that_others_can_read_is_refused() {
        use std::os::unix::fs::PermissionsExt as _;
        let dir = scratch("open");
        let path = dir.join("s.state");
        create(&path, &sample().to_text()).unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(matches!(read(&path), Err(Error::State(m)) if m.contains("chmod 600")));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// A named pipe blocks an open until something writes to it, so it is refused before any open
    /// that waits, and the step ends at once rather than never.
    #[cfg(unix)]
    #[test]
    fn a_named_pipe_is_refused_and_does_not_hang() {
        use std::os::unix::ffi::OsStrExt as _;
        let dir = scratch("fifo");
        let path = dir.join("s.state");
        let c = std::ffi::CString::new(path.as_os_str().as_bytes()).unwrap();
        // SAFETY: `c` is a valid NUL-terminated path that outlives the call.
        assert_eq!(unsafe { libc::mkfifo(c.as_ptr(), 0o600) }, 0);
        for destroy_it in [false, true] {
            let (sender, receiver) = std::sync::mpsc::channel();
            let p = path.clone();
            std::thread::spawn(move || {
                let outcome = if destroy_it {
                    destroy(&p)
                } else {
                    read(&p).map(|_| ())
                };
                let _ = sender.send(outcome);
            });
            let outcome = receiver
                .recv_timeout(std::time::Duration::from_secs(5))
                .expect("the step waited on a named pipe");
            assert!(matches!(outcome, Err(Error::State(m)) if m.contains("regular file")));
        }
        assert!(
            path.exists(),
            "a pipe is not removed as if it held a secret"
        );
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn a_link_is_not_followed() {
        let dir = scratch("link");
        let real = dir.join("real");
        create(&real, &sample().to_text()).unwrap();
        let link = dir.join("link");
        std::os::unix::fs::symlink(&real, &link).unwrap();
        assert!(matches!(read(&link), Err(Error::State(_))));
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

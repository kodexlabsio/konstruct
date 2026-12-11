//! The run records a ledger reads, and the ledger or sample a verifier reads, and the records a run
//! writes.
//!
//! A file is looked at without following a link before it is opened, opened from its directory's
//! descriptor without following a link (`crate::seedfiles::open`), and checked once open to be the
//! regular file looked at, with one name, so a FIFO or a device is never opened and nothing
//! swapped in between is read. It is read in pieces against a deadline, within its own cap and the
//! cap of everything one ledger reads. A directory is listed without following its entries'
//! links, and an entry that is not read is reported with a code, never read.
//!
//! A record is written into `runs/` of the run's output folder: the folder, itself not a link, is
//! opened without following one, `runs/` is made or opened from it without following one and set
//! to its owner alone, and the record is created there, new, readable by its owner alone.

use std::ffi::OsString;
use std::fs::File;
use std::io::Read as _;
use std::path::{Path, PathBuf};

use super::{Error, label};
use crate::handshake::group::Deadline;
use crate::seedfiles::Failure;

/// The largest run record read. A record holds one run's receipt: its results' rows, the numbers
/// of its answer and the claims the Auditor judged.
pub const MAX_RECORD_BYTES: u64 = 16 << 20;
/// The largest ledger or sample read.
pub const MAX_LEDGER_BYTES: u64 = 1 << 30;
/// The most files one ledger, check or sample looks at.
pub const MAX_FILES: usize = 1_000_000;
/// The most bytes of run records one ledger, check or sample reads in all.
pub const MAX_TOTAL_BYTES: u64 = 4 << 30;
/// The folder of an output folder that holds the run records.
pub const RUNS: &str = "runs";

/// Why a file found was not read, as a ledger records it: a code, one of a closed set.
pub const UNREADABLE: &str = "unreadable";
pub const LINK: &str = "link";
pub const NOT_REGULAR: &str = "not_regular";
pub const TOO_LARGE: &str = "too_large";
/// The codes of a file that was found and not read.
pub const UNREAD: [&str; 4] = [UNREADABLE, LINK, NOT_REGULAR, TOO_LARGE];

const PIECE: usize = 1 << 20;

/// One file a ledger was given or found: its name as a ledger may show it, and its bytes or the
/// code of why they were not read.
#[derive(Debug, Clone)]
pub struct Found {
    pub name: String,
    pub bytes: Result<Vec<u8>, &'static str>,
}

/// A file's name as a ledger shows it: the last part of its path, when that is a label; a name
/// that could reorder or hide text is shown as a placeholder.
pub fn shown_name(path: &Path) -> String {
    path.file_name()
        .and_then(|n| n.to_str())
        .filter(|n| label(n))
        .map_or_else(|| "(a name that cannot be shown)".to_owned(), str::to_owned)
}

fn code_of(failure: &Failure) -> &'static str {
    match failure {
        Failure::NotRegular => NOT_REGULAR,
        Failure::HardLink | Failure::Link(_) => LINK,
        #[cfg(unix)]
        Failure::System(code, _) if *code == libc::ELOOP => LINK,
        Failure::System(..) | Failure::Changed => UNREADABLE,
    }
}

/// `name` in `directory`, opened as the regular file it was when looked at.
fn open_in(directory: &Path, name: OsString) -> Result<File, Failure> {
    let directory = if directory.as_os_str().is_empty() {
        Path::new(".")
    } else {
        directory
    };
    crate::seedfiles::open(directory, &[name])
}

/// The bytes of an open file, at most `cap`, read in pieces before `deadline`.
fn read_open(file: File, shown: &Path, cap: u64, deadline: &Deadline) -> Result<Vec<u8>, Error> {
    let io = |e: std::io::Error| Error::Io(format!("cannot read {}: {e}", shown.display()));
    let size = file.metadata().map_err(io)?.len();
    if size > cap {
        return Err(Error::TooLarge(format!(
            "{} is {size} bytes; at most {cap} are read",
            shown.display()
        )));
    }
    let mut bytes = Vec::with_capacity(usize::try_from(size).unwrap_or(0));
    // The file may grow after the check: read one byte past the cap and refuse it.
    let mut file = file.take(cap + 1);
    let mut piece = vec![0u8; PIECE];
    loop {
        deadline.check()?;
        let n = file.read(&mut piece).map_err(io)?;
        if n == 0 {
            break;
        }
        bytes.extend_from_slice(&piece[..n]);
    }
    if bytes.len() as u64 > cap {
        return Err(Error::TooLarge(format!(
            "{} is larger than the {cap} bytes allowed",
            shown.display()
        )));
    }
    Ok(bytes)
}

/// The bytes of the regular file at `path`, at most `cap` of them, read before `deadline`. The
/// directory it is in is the caller's to name; the file itself is never a link.
///
/// # Errors
///
/// [`Error::Io`] for a link, a file with another name, a device, a pipe or a file that cannot be
/// read, [`Error::TooLarge`] for one past `cap`, and [`Error::Deadline`] when the time is up.
pub fn read(path: &Path, cap: u64, deadline: &Deadline) -> Result<Vec<u8>, Error> {
    let meta = std::fs::symlink_metadata(path)
        .map_err(|e| Error::Io(format!("cannot read {}: {e}", path.display())))?;
    if meta.file_type().is_symlink() {
        return Err(Error::Io(format!(
            "{} is a link; name the file it points to",
            path.display()
        )));
    }
    let name = path
        .file_name()
        .ok_or_else(|| Error::Io(format!("{} is not a regular file", path.display())))?;
    let file =
        open_in(path.parent().unwrap_or(Path::new(".")), name.to_owned()).map_err(|failure| {
            match code_of(&failure) {
                LINK => Error::Io(format!(
                    "{} is a link, or another name leads to it; name the file itself",
                    path.display()
                )),
                NOT_REGULAR => Error::Io(format!("{} is not a regular file", path.display())),
                _ => Error::Io(format!(
                    "cannot read {}: {}",
                    path.display(),
                    match failure {
                        Failure::System(code, _) => crate::seedfiles::message(code),
                        _ => "it changed while it was opened".to_owned(),
                    }
                )),
            }
        })?;
    read_open(file, path, cap, deadline)
}

/// What one ledger, check or sample has read so far.
struct Reading<'a> {
    deadline: &'a Deadline,
    files: usize,
    bytes: u64,
    cap: u64,
}

impl Reading<'_> {
    fn count(&mut self) -> Result<(), Error> {
        self.files += 1;
        if self.files > MAX_FILES {
            return Err(Error::TooLarge(format!(
                "more than {MAX_FILES} run records; give a shorter period's directory"
            )));
        }
        Ok(())
    }

    /// One record named `name` in `directory`: its bytes, or the code of why they were not read.
    fn one(&mut self, directory: &Path, name: OsString, link: bool) -> Result<Found, Error> {
        self.count()?;
        let path = directory.join(&name);
        let shown = shown_name(&path);
        if link {
            return Ok(Found {
                name: shown,
                bytes: Err(LINK),
            });
        }
        let bytes = match open_in(directory, name) {
            Err(failure) => Err(code_of(&failure)),
            Ok(file) => match read_open(file, &path, MAX_RECORD_BYTES, self.deadline) {
                Ok(bytes) => {
                    self.bytes += bytes.len() as u64;
                    if self.bytes > self.cap {
                        return Err(Error::TooLarge(format!(
                            "the run records are more than {} bytes in all; give a shorter \
                             period's directory",
                            self.cap
                        )));
                    }
                    Ok(bytes)
                }
                Err(Error::Deadline) => return Err(Error::Deadline),
                Err(Error::TooLarge(_)) => Err(TOO_LARGE),
                Err(_) => Err(UNREADABLE),
            },
        };
        Ok(Found { name: shown, bytes })
    }
}

/// Visits every run record in `paths`: a file named is one record; a directory holds one in each
/// entry whose name ends `.json`, in the order of their names. An entry that is a link, a device
/// or a pipe is visited with the code of why it was not read, so a record left out is counted.
///
/// # Errors
///
/// [`Error::Io`] for a path named that is a link or cannot be listed, [`Error::TooLarge`] past
/// [`MAX_FILES`] or [`MAX_TOTAL_BYTES`], [`Error::Deadline`] when the time is up, and whatever
/// `visit` returns.
pub fn gather(
    paths: &[PathBuf],
    deadline: &Deadline,
    visit: impl FnMut(Found) -> Result<(), Error>,
) -> Result<(), Error> {
    gather_within(paths, deadline, MAX_TOTAL_BYTES, visit)
}

/// [`gather`], reading at most `cap` bytes in all.
pub(crate) fn gather_within(
    paths: &[PathBuf],
    deadline: &Deadline,
    cap: u64,
    mut visit: impl FnMut(Found) -> Result<(), Error>,
) -> Result<(), Error> {
    let mut reading = Reading {
        deadline,
        files: 0,
        bytes: 0,
        cap,
    };
    for path in paths {
        let meta = std::fs::symlink_metadata(path)
            .map_err(|e| Error::Io(format!("cannot read {}: {e}", path.display())))?;
        if meta.file_type().is_symlink() {
            return Err(Error::Io(format!(
                "{} is a link; name the file or directory it points to",
                path.display()
            )));
        }
        if !meta.is_dir() {
            let name = path.file_name().map(ToOwned::to_owned).unwrap_or_default();
            let directory = path.parent().unwrap_or(Path::new("."));
            visit(reading.one(directory, name, false)?)?;
            continue;
        }
        let mut entries = Vec::new();
        for entry in std::fs::read_dir(path)
            .map_err(|e| Error::Io(format!("cannot list {}: {e}", path.display())))?
        {
            deadline.check()?;
            let entry =
                entry.map_err(|e| Error::Io(format!("cannot list {}: {e}", path.display())))?;
            let name = entry.file_name();
            if name.as_encoded_bytes().ends_with(b".json") {
                // The entry's own type, which a link does not take from what it points to.
                let link = entry.file_type().is_ok_and(|t| t.is_symlink());
                entries.push((name, link));
                if reading.files + entries.len() > MAX_FILES {
                    return Err(Error::TooLarge(format!(
                        "more than {MAX_FILES} run records; give a shorter period's directory"
                    )));
                }
            }
        }
        entries.sort();
        for (name, link) in entries {
            deadline.check()?;
            visit(reading.one(path, name, link)?)?;
        }
    }
    Ok(())
}

/// Writes `bytes` as the new record `name` in `out_dir/runs/`, readable by its owner alone, and
/// returns its path. `out_dir` must not be a link, nor `runs/` in it, and `name` must be new.
///
/// # Errors
///
/// [`Error::Io`] for an output folder or `runs/` that is a link, not a directory, or cannot be
/// written, and for a name already taken.
pub fn write_record(out_dir: &Path, name: &str, bytes: &[u8]) -> Result<PathBuf, Error> {
    let meta = std::fs::symlink_metadata(out_dir)
        .map_err(|e| Error::Io(format!("cannot write into {}: {e}", out_dir.display())))?;
    if meta.file_type().is_symlink() || !meta.is_dir() {
        return Err(Error::Io(format!(
            "{} is a link or not a directory; no run record is written through it",
            out_dir.display()
        )));
    }
    let path = out_dir.join(RUNS).join(name);
    write_in(out_dir, name, bytes).map_err(|e| {
        Error::Io(format!(
            "cannot write the run record {}: {e}",
            path.display()
        ))
    })?;
    Ok(path)
}

#[cfg(unix)]
fn write_in(out_dir: &Path, name: &str, bytes: &[u8]) -> std::io::Result<()> {
    use std::ffi::CString;
    use std::io::Write as _;
    use std::os::fd::{AsRawFd as _, FromRawFd as _, OwnedFd};
    use std::os::unix::ffi::OsStrExt as _;

    fn c(text: &[u8]) -> std::io::Result<CString> {
        CString::new(text).map_err(|_| std::io::Error::from_raw_os_error(libc::EINVAL))
    }
    fn open_at(
        directory: libc::c_int,
        name: &CString,
        flags: libc::c_int,
        mode: libc::c_uint,
    ) -> std::io::Result<OwnedFd> {
        loop {
            // SAFETY: `name` is NUL-terminated and outlives the call; `directory` is AT_FDCWD or
            // a descriptor this function's caller owns.
            let fd =
                unsafe { libc::openat(directory, name.as_ptr(), flags | libc::O_CLOEXEC, mode) };
            if fd >= 0 {
                // SAFETY: openat returned a new descriptor that nothing else owns.
                return Ok(unsafe { OwnedFd::from_raw_fd(fd) });
            }
            let error = std::io::Error::last_os_error();
            if error.kind() != std::io::ErrorKind::Interrupted {
                return Err(error);
            }
        }
    }
    let directory = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW;
    let out = open_at(
        libc::AT_FDCWD,
        &c(out_dir.as_os_str().as_bytes())?,
        directory,
        0,
    )?;
    let runs = c(RUNS.as_bytes())?;
    // SAFETY: `out` is an open directory descriptor and `runs` a NUL-terminated name.
    if unsafe { libc::mkdirat(out.as_raw_fd(), runs.as_ptr(), 0o700) } != 0 {
        let error = std::io::Error::last_os_error();
        if error.kind() != std::io::ErrorKind::AlreadyExists {
            return Err(error);
        }
    }
    let folder = open_at(out.as_raw_fd(), &runs, directory, 0)?;
    // SAFETY: `folder` is an open directory descriptor.
    if unsafe { libc::fchmod(folder.as_raw_fd(), 0o700) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let file = open_at(
        folder.as_raw_fd(),
        &c(name.as_bytes())?,
        libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW,
        0o600,
    )?;
    let mut file = File::from(file);
    file.write_all(bytes)?;
    file.sync_all()
}

#[cfg(windows)]
fn write_in(out_dir: &Path, name: &str, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write as _;
    let folder = out_dir.join(RUNS);
    match std::fs::create_dir(&folder) {
        Err(e) if e.kind() != std::io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    let meta = std::fs::symlink_metadata(&folder)?;
    if meta.file_type().is_symlink() || !meta.is_dir() {
        return Err(std::io::Error::other("runs is a link or not a directory"));
    }
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(folder.join(name))?;
    file.write_all(bytes)?;
    file.sync_all()
}

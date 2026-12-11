//! The files a pledge check reads: a schedule, an offer, an answer or a receipt, each opened without
//! following a link and without waiting on a pipe, checked to be a regular file no larger than its
//! cap, and read in pieces against the step's deadline. A path an agent names can then not make a
//! step read a device, hang on a named pipe or read past what the step allows.

use std::io::Read as _;
use std::path::Path;

use sha2::{Digest, Sha256};

use crate::handshake::Error;
use crate::handshake::group::Deadline;

/// The largest schedule read.
pub const MAX_SCHEDULE_BYTES: u64 = 1 << 30;

const PIECE: usize = 1 << 20;

fn open(path: &Path) -> Result<std::fs::File, Error> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt as _;
        // O_NONBLOCK so that a named pipe opens at once and the type check refuses it; a regular
        // file reads the same either way.
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    options.open(path).map_err(|e| {
        #[cfg(unix)]
        if e.raw_os_error() == Some(libc::ELOOP) {
            return Error::Io(format!(
                "{} is a link; name the file it points to",
                path.display()
            ));
        }
        Error::Io(format!("cannot read {}: {e}", path.display()))
    })
}

/// The bytes of the regular file at `path`, at most `cap` of them, read before `deadline`.
///
/// # Errors
///
/// [`Error::Io`] for a link, a device, a pipe or a file that cannot be read,
/// [`Error::TooLarge`] for one past `cap`, and [`Error::Deadline`] when the time is up.
pub fn read(path: &Path, cap: u64, deadline: &Deadline) -> Result<Vec<u8>, Error> {
    let io = |e: std::io::Error| Error::Io(format!("cannot read {}: {e}", path.display()));
    let file = open(path)?;
    let meta = file.metadata().map_err(io)?;
    if !meta.is_file() {
        return Err(Error::Io(format!(
            "{} is not a regular file",
            path.display()
        )));
    }
    if meta.len() > cap {
        return Err(Error::TooLarge(format!(
            "{} is {} bytes; at most {cap} are read",
            path.display(),
            meta.len()
        )));
    }
    let mut bytes = Vec::with_capacity(usize::try_from(meta.len()).unwrap_or(0));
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
            path.display()
        )));
    }
    Ok(bytes)
}

/// A schedule's bytes and their SHA-256, so that the bytes committed to are the bytes read.
///
/// # Errors
///
/// As [`read`].
pub fn schedule(path: &Path, deadline: &Deadline) -> Result<(Vec<u8>, [u8; 32]), Error> {
    let bytes = read(path, MAX_SCHEDULE_BYTES, deadline)?;
    let digest = Sha256::digest(&bytes).into();
    Ok((bytes, digest))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "konstruct-pledge-files-{}-{name}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn a_file_is_read_whole_with_its_digest() {
        let dir = scratch("whole");
        let path = dir.join("book.csv");
        std::fs::write(&path, b"vin\n1\n").unwrap();
        let (bytes, digest) = schedule(&path, &Deadline::after(60)).unwrap();
        assert_eq!(bytes, b"vin\n1\n");
        assert_eq!(digest, <[u8; 32]>::from(Sha256::digest(b"vin\n1\n")));
        assert!(matches!(
            read(&path, 3, &Deadline::after(60)),
            Err(Error::TooLarge(_))
        ));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn a_device_a_pipe_and_a_link_are_refused_without_hanging() {
        let dir = scratch("special");
        let deadline = Deadline::after(60);
        assert!(matches!(
            read(Path::new("/dev/zero"), 1 << 20, &deadline),
            Err(Error::Io(m)) if m.contains("not a regular file")
        ));
        assert!(read(&dir, 1 << 20, &deadline).is_err());
        let pipe = dir.join("pipe");
        let name = std::ffi::CString::new(pipe.to_str().unwrap()).unwrap();
        // SAFETY: `name` is a valid NUL-terminated path that outlives the call.
        assert_eq!(unsafe { libc::mkfifo(name.as_ptr(), 0o600) }, 0);
        assert!(matches!(
            read(&pipe, 1 << 20, &deadline),
            Err(Error::Io(m)) if m.contains("not a regular file")
        ));
        let target = dir.join("book.csv");
        std::fs::write(&target, b"x").unwrap();
        let link = dir.join("link.csv");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert!(matches!(
            read(&link, 1 << 20, &deadline),
            Err(Error::Io(m)) if m.contains("link")
        ));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_read_past_its_deadline_stops() {
        let dir = scratch("late");
        let path = dir.join("book.csv");
        std::fs::write(&path, b"x").unwrap();
        assert!(matches!(
            read(&path, 1 << 20, &Deadline::after(0)),
            Err(Error::Deadline)
        ));
        std::fs::remove_dir_all(dir).unwrap();
    }
}

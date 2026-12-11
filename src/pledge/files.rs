//! The files a pledge check reads: a schedule, an offer, an answer or a receipt, each looked at and
//! opened without following a link and never opened when it is a pipe or a device, checked once
//! open to be the regular file looked at, no larger than its cap, and read in pieces against the
//! step's deadline. A path an agent names can then not make a step read a device, hang on a named
//! pipe, read a file swapped in after it was looked at, or read past what the step allows.

use std::path::Path;

use sha2::{Digest, Sha256};

use crate::handshake::Error;
use crate::handshake::group::Deadline;

/// The largest schedule read.
pub const MAX_SCHEDULE_BYTES: u64 = 1 << 30;

/// The bytes of the regular file at `path`, at most `cap` of them, read before `deadline`: looked
/// at without following a link, opened from its directory without following one, and checked once
/// open to be the file looked at, as `konstruct attest` reads a record.
///
/// # Errors
///
/// [`Error::Io`] for a link, a file with another name, a device, a pipe or a file that cannot be
/// read, [`Error::TooLarge`] for one past `cap`, and [`Error::Deadline`] when the time is up.
pub fn read(path: &Path, cap: u64, deadline: &Deadline) -> Result<Vec<u8>, Error> {
    crate::attest::files::read(path, cap, deadline)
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
        // A second name for a file is refused too: it may be a file the step was not given.
        let hard = dir.join("hard.csv");
        std::fs::hard_link(&target, &hard).unwrap();
        assert!(matches!(
            read(&hard, 1 << 20, &deadline),
            Err(Error::Io(m)) if m.contains("another name")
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

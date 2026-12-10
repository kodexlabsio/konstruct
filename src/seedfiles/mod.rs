//! A project's dbt seed files, checked and read without following anything out of the project.
//!
//! `konstruct verify --conflicts` and `--why` read a dbt seed from its CSV file when the warehouse
//! does not hold it. The path comes from the project, so it is untrusted, and so are the seed's
//! options. This module is the one place such a file is opened:
//!
//! * the path is relative, inside the project, with no `..` and no component named `.git`, in any
//!   spelling Windows or HFS+ would read as `.git` ([`parts`]);
//! * each directory on the way is opened without following a link, from the one before it, and so
//!   is the file, which must be a regular file with no other hard link, checked before it is opened
//!   (a FIFO is never opened) and again once open, so neither a link nor a file swapped in during
//!   the walk reads anything else ([`open`]);
//!
//!   The hard-link check guards against what a repository contains (a file of `.git` linked into a
//!   seed folder), not against another process racing the walk.
//! * a file is copied to a private directory in chunks ([`copy`]), never held whole, so a seed of
//!   the largest size costs a buffer, not its size.
//!
//! The DuckDB connection that reads the copies is driven from [`python`]: DuckDB never sees the
//! project's path.

use std::fs::File;
use std::io::{self, Read, Write};
use std::path::Path;
use std::sync::OnceLock;

use regex::Regex;

use crate::keys;

#[cfg(feature = "python")]
pub(crate) mod python;

/// The name of the database the seeds are read into, in the private directory.
pub const DATABASE: &str = "seeds.duckdb";

/// The code points HFS+ leaves out when it compares names, so that `.g\u{200c}it` is `.git` there
/// (the list git checks for the same reason).
fn hfs_ignored(c: char) -> bool {
    matches!(c, '\u{200C}'..='\u{200F}' | '\u{202A}'..='\u{202E}' | '\u{206A}'..='\u{206F}' | '\u{FEFF}')
}

/// Whether a component, read as Windows and HFS+ read it, is `.git`, empty or `GIT~1` (the short
/// name Windows can give `.git`). Without trailing dots and spaces or a stream after `:`, and
/// without the code points HFS+ ignores.
fn names_git(part: &str) -> bool {
    let kept: String = part.chars().filter(|&c| !hfs_ignored(c)).collect();
    let name = kept.split(':').next().unwrap_or("");
    let read = name.trim_end_matches(['.', ' ']).to_lowercase();
    if read.is_empty() || read == ".git" {
        return true;
    }
    static SHORT: OnceLock<Regex> = OnceLock::new();
    SHORT
        .get_or_init(|| Regex::new(r"\Agit~\d+\z").expect("a valid expression"))
        .is_match(&read)
}

/// Whether Windows reads a component as a device (`CON`, `PRN`, `AUX`, `NUL`, `COM1` to `COM9`,
/// `LPT1` to `LPT9`, the superscript digits too) whatever its extension or case, with trailing dots
/// and spaces ignored, so that no spelling opens the console or a port. Checked on every platform,
/// so that what a project may name does not depend on the system it is read on.
fn names_device(part: &str) -> bool {
    let name = part.split(':').next().unwrap_or("");
    let stem = name
        .split('.')
        .next()
        .unwrap_or("")
        .trim_end_matches(' ')
        .to_ascii_lowercase();
    match stem.as_str() {
        "con" | "prn" | "aux" | "nul" | "conin$" | "conout$" => true,
        other => {
            let digit = other
                .strip_prefix("com")
                .or_else(|| other.strip_prefix("lpt"))
                .and_then(|rest| rest.chars().next().filter(|_| rest.chars().count() == 1));
            digit.is_some_and(|d| matches!(d, '1'..='9' | '\u{b9}' | '\u{b2}' | '\u{b3}'))
        }
    }
}

/// Why a path is not one of the project's files.
#[derive(Debug, PartialEq, Eq)]
pub enum Refusal {
    /// It is absolute, leaves the project or runs through `.git`.
    Outside,
    /// It names a device, as this path (its components joined by `/`).
    Device(String),
}

/// The components of a project-relative path (a key of [`keys`], so a lone surrogate is kept), or
/// why it is none.
pub fn parts(relative: &str) -> Result<Vec<&str>, Refusal> {
    let outside = Err(Refusal::Outside);
    if relative.is_empty() || relative.contains(['\\', '\0']) || relative.starts_with('/') {
        return outside;
    }
    // A drive: the second code point is a colon. A lone surrogate is two characters of the key.
    let mut points = relative.chars();
    if points.next() == Some(keys::ESCAPE) {
        points.next();
    }
    if points.next() == Some(':') {
        return outside;
    }
    let found: Vec<&str> = relative
        .split('/')
        .filter(|part| !part.is_empty() && *part != ".")
        .collect();
    if found.is_empty() || found.iter().any(|part| names_git(part)) {
        return outside;
    }
    if found.iter().any(|part| names_device(part)) {
        return Err(Refusal::Device(found.join("/")));
    }
    Ok(found)
}

/// The delimiter of a seed: the one given when it is a single character that is not a line break
/// or NUL, else a comma.
pub fn delimiter(value: Option<&str>) -> &str {
    match value {
        Some(text) if keys::length(text) == 1 && !matches!(text, "\n" | "\r" | "\0") => text,
        _ => ",",
    }
}

fn type_pattern() -> &'static Regex {
    static TYPE: OnceLock<Regex> = OnceLock::new();
    // `\s` is Python's: Unicode white space and the four separators `\x1c` to `\x1f`.
    TYPE.get_or_init(|| {
        let space = r"[\s\x1c-\x1f]*";
        Regex::new(&format!(
            r"\A[A-Za-z][A-Za-z0-9_ ]*(\({space}\d+{space}(,{space}\d+{space})?\))?\z"
        ))
        .expect("a valid expression")
    })
}

/// Whether `value` is a column type as dbt's `column_types` gives it, once stripped as Python's
/// `str.strip` does: a name, with a precision and scale.
pub fn column_type(value: &str) -> bool {
    type_pattern().is_match(crate::pysyntax::text::strip(value))
}

/// Whether DuckDB reads no character of `directory` as a pattern.
pub fn plain_directory(directory: &str) -> bool {
    !directory.is_empty()
        && directory
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '/' | '-'))
}

/// Why a file could not be opened.
#[derive(Debug, PartialEq, Eq)]
pub enum Failure {
    /// The system refused, with this `errno`, at the project's root (`None`) or the part of this
    /// number.
    System(i32, Option<usize>),
    /// Not a regular file: a FIFO, a device, a directory.
    NotRegular,
    /// Another name leads to the file, which may be a file of `.git`.
    HardLink,
    /// The file opened is not the one looked at.
    Changed,
    /// This path, on the way or the file itself, is a link or a junction (where a descriptor
    /// cannot open each part from the one before, each is looked at in turn).
    Link(std::path::PathBuf),
}

// The widths of `stat`'s fields differ by platform (a mode is 16 bits on macOS and 32 on Linux), so
// the conversions that are the identity here are not on another target.
#[cfg(unix)]
#[allow(clippy::useless_conversion, clippy::unnecessary_cast)]
mod unix {
    use std::ffi::{CStr, CString, OsString};
    use std::fs::File;
    use std::mem::MaybeUninit;
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::MetadataExt;
    use std::path::Path;

    use super::Failure;

    fn errno() -> i32 {
        std::io::Error::last_os_error()
            .raw_os_error()
            .unwrap_or(libc::EIO)
    }

    fn name(bytes: &[u8]) -> Result<CString, i32> {
        CString::new(bytes).map_err(|_| libc::EINVAL)
    }

    fn open_at(directory: libc::c_int, name: &CStr, flags: libc::c_int) -> Result<OwnedFd, i32> {
        loop {
            // SAFETY: `name` is a NUL-terminated string that outlives the call, and `directory`
            // is AT_FDCWD or a descriptor this module owns and has not closed.
            let fd = unsafe { libc::openat(directory, name.as_ptr(), flags | libc::O_CLOEXEC) };
            if fd >= 0 {
                // SAFETY: openat returned a new descriptor that nothing else owns.
                return Ok(unsafe { OwnedFd::from_raw_fd(fd) });
            }
            let code = errno();
            if code != libc::EINTR {
                return Err(code);
            }
        }
    }

    fn status_at(directory: libc::c_int, name: &CStr) -> Result<libc::stat, i32> {
        loop {
            let mut found = MaybeUninit::<libc::stat>::uninit();
            // SAFETY: as for `open_at`; `found` is a stat's size and is read only after success.
            let done = unsafe {
                libc::fstatat(
                    directory,
                    name.as_ptr(),
                    found.as_mut_ptr(),
                    libc::AT_SYMLINK_NOFOLLOW,
                )
            };
            if done == 0 {
                // SAFETY: fstatat filled it in.
                return Ok(unsafe { found.assume_init() });
            }
            let code = errno();
            if code != libc::EINTR {
                return Err(code);
            }
        }
    }

    fn regular(mode: u32, links: u64) -> Result<(), Failure> {
        if mode & u32::from(libc::S_IFMT) != u32::from(libc::S_IFREG) {
            return Err(Failure::NotRegular);
        }
        if links > 1 {
            return Err(Failure::HardLink);
        }
        Ok(())
    }

    /// The file opened as `descriptor`, when it is the regular file `before` described.
    fn same(descriptor: OwnedFd, before: &libc::stat) -> Result<File, Failure> {
        let file = File::from(descriptor);
        let info = file
            .metadata()
            .map_err(|e| Failure::System(e.raw_os_error().unwrap_or(libc::EIO), None))?;
        regular(info.mode(), info.nlink())?;
        if info.ino() != u64::from(before.st_ino) || info.dev() != before.st_dev as u64 {
            return Err(Failure::Changed);
        }
        Ok(file)
    }

    /// The root opened, and each of `directories` from the one before without following a link.
    fn descend(root: &Path, directories: &[OsString]) -> Result<OwnedFd, Failure> {
        let root = name(root.as_os_str().as_bytes()).map_err(|e| Failure::System(e, None))?;
        let mut current = open_at(libc::AT_FDCWD, &root, libc::O_RDONLY | libc::O_DIRECTORY)
            .map_err(|e| Failure::System(e, None))?;
        for (at, part) in directories.iter().enumerate() {
            let part = name(part.as_bytes()).map_err(|e| Failure::System(e, Some(at)))?;
            current = open_at(
                current.as_raw_fd(),
                &part,
                libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW,
            )
            .map_err(|e| Failure::System(e, Some(at)))?;
        }
        Ok(current)
    }

    /// Whether the directories `directories` of `root` can be walked as [`open`] walks them.
    pub fn walk(root: &Path, directories: &[OsString]) -> Result<(), Failure> {
        descend(root, directories).map(drop)
    }

    /// The regular file `root/parts`, each component opened from the one before without following a
    /// link. The file is looked at before it is opened, so a FIFO or a device is never opened (which
    /// could block), and again once open, so nothing swapped in between is read.
    pub fn open(root: &Path, parts: &[OsString]) -> Result<File, Failure> {
        let (last, directories) = parts.split_last().ok_or(Failure::NotRegular)?;
        let current = descend(root, directories)?;
        let at = directories.len();
        let last = name(last.as_bytes()).map_err(|e| Failure::System(e, Some(at)))?;
        let before =
            status_at(current.as_raw_fd(), &last).map_err(|e| Failure::System(e, Some(at)))?;
        regular(u32::from(before.st_mode), u64::from(before.st_nlink))?;
        let opened = open_at(
            current.as_raw_fd(),
            &last,
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK,
        )
        .map_err(|e| Failure::System(e, Some(at)))?;
        same(opened, &before)
    }

    #[cfg(test)]
    pub fn swapped(path: &Path, other: &Path) -> Result<File, Failure> {
        let looked_at = name(path.as_os_str().as_bytes()).unwrap();
        let before = status_at(libc::AT_FDCWD, &looked_at).unwrap();
        let opened = open_at(
            libc::AT_FDCWD,
            &name(other.as_os_str().as_bytes()).unwrap(),
            libc::O_RDONLY,
        )
        .unwrap();
        same(opened, &before)
    }
}

#[cfg(unix)]
pub use unix::{open, walk};

#[cfg(windows)]
mod windows;

#[cfg(windows)]
pub use windows::{open, walk};

#[cfg(not(any(unix, windows)))]
compile_error!("the seed reader opens files on Unix and Windows only");

/// The text of `code`, as the C library or the system gives it.
pub fn message(code: i32) -> String {
    let text = io::Error::from_raw_os_error(code).to_string();
    // Rust appends " (os error N)"; Python's message is the system's alone.
    text.split(" (os error").next().unwrap_or("").to_owned()
}

/// The size of an open file.
pub fn size(file: &File) -> io::Result<u64> {
    Ok(file.metadata()?.len())
}

fn fill(file: &mut File, buffer: &mut [u8]) -> io::Result<usize> {
    loop {
        match file.read(buffer) {
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            other => return other,
        }
    }
}

/// The bytes of `file`, or `None` when it holds more than `limit`: it is read no further than one
/// byte past it, whatever its size was said to be.
pub fn read_limited(mut file: File, limit: u64) -> io::Result<Option<Vec<u8>>> {
    let length = size(&file)?;
    if length > limit {
        return Ok(None);
    }
    let mut data = Vec::with_capacity(usize::try_from(length).unwrap_or(0));
    (&mut file)
        .take(limit.saturating_add(1))
        .read_to_end(&mut data)?;
    Ok((data.len() as u64 <= limit).then_some(data))
}

/// What became of a file that was copied.
#[derive(Debug, PartialEq, Eq)]
pub enum Copied {
    /// The copy is complete, of this many bytes.
    Done(u64),
    /// The file is larger than the most one file may be; there is no copy.
    TooLarge,
    /// With the files copied before it (`copied` bytes) it would pass the most all may be; there is
    /// no copy.
    Total,
}

/// Why a copy failed: the seed could not be read (it is left out, with the reason), or the copy
/// could not be written (the load stops, as the disk is not the seed's fault).
#[derive(Debug)]
pub enum CopyError {
    Read(io::Error),
    Write(io::Error),
}

/// Copies `file` to `to` in chunks: the file is never held, and a file that turns out too large
/// stops being written as soon as that is known. `copied` is what the files before it came to.
pub fn copy(
    mut file: File,
    to: &Path,
    copied: u64,
    max_bytes: u64,
    max_total: u64,
) -> Result<Copied, CopyError> {
    if size(&file).map_err(CopyError::Read)? > max_bytes {
        return Ok(Copied::TooLarge);
    }
    let mut out = Some(File::create(to).map_err(CopyError::Write)?);
    let mut buffer = vec![0_u8; 1 << 20];
    let mut length = 0_u64;
    loop {
        let room = max_bytes.saturating_add(1) - length;
        let want = usize::try_from(room.min(buffer.len() as u64)).unwrap_or(buffer.len());
        if want == 0 {
            break;
        }
        let got = match fill(&mut file, &mut buffer[..want]) {
            Ok(got) => got,
            Err(error) => {
                drop(out);
                let _ = std::fs::remove_file(to);
                return Err(CopyError::Read(error));
            }
        };
        if got == 0 {
            break;
        }
        length += got as u64;
        if out.is_some() && copied.saturating_add(length) > max_total {
            out = None;
            let _ = std::fs::remove_file(to);
        }
        if let Some(out) = out.as_mut() {
            out.write_all(&buffer[..got]).map_err(CopyError::Write)?;
        }
    }
    if length > max_bytes {
        drop(out);
        let _ = std::fs::remove_file(to);
        return Ok(Copied::TooLarge);
    }
    if out.is_none() {
        return Ok(Copied::Total);
    }
    Ok(Copied::Done(length))
}

#[cfg(test)]
mod tests {
    use std::ffi::OsString;
    use std::fs;
    use std::path::PathBuf;

    use super::*;

    struct Scratch(PathBuf);

    impl Scratch {
        fn new(label: &str) -> Self {
            let path = std::env::temp_dir().join(format!(
                "konstruct-seedfiles-{label}-{}",
                std::process::id()
            ));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).unwrap();
            Self(path)
        }

        fn file(&self, relative: &str, content: &[u8]) {
            let path = self.0.join(relative);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, content).unwrap();
        }
    }

    impl Drop for Scratch {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn names(parts: &[&str]) -> Vec<OsString> {
        parts.iter().map(OsString::from).collect()
    }

    #[test]
    fn a_path_inside_the_project_is_its_components() {
        assert_eq!(parts("seeds/./a//b.csv").unwrap(), ["seeds", "a", "b.csv"]);
        assert_eq!(parts("a.csv").unwrap(), ["a.csv"]);
    }

    #[test]
    fn a_path_that_leaves_the_project_or_names_git_in_any_spelling_has_no_components() {
        for path in [
            "",
            ".",
            "./",
            "/etc/passwd",
            "//x",
            "../x.csv",
            "seeds/../../x.csv",
            "a\\b.csv",
            "a\0b",
            "C:/x.csv",
            "c:x",
            "a:/x",
            ".git/config",
            ".git./config",
            ".GIT::$DATA/config",
            "GIT~1/config",
            "git~12",
            "git~\u{661}/x",
            "seeds/.git /config",
            "seeds/... /x.csv",
            ".g\u{200c}it/config",
            "seeds/.GI\u{feff}T/config",
            "\u{200e}.git/hooks/x.csv",
        ] {
            assert_eq!(parts(path), Err(Refusal::Outside), "{path:?}");
        }
        for path in ["gitx/a", "git~/a", "git~a/a", ".gitignore/a", "git1/a"] {
            assert!(parts(path).is_ok(), "{path:?}");
        }
    }

    #[test]
    fn a_device_name_is_refused_in_any_spelling_and_a_name_that_only_starts_like_one_is_not() {
        for path in [
            "seeds/CON.csv",
            "con",
            "seeds/Nul.tar.gz",
            "aux.",
            "prn .csv",
            "COM1.csv",
            "lpt9",
            "Com\u{b9}.csv",
            "CON::$DATA",
            "CON/x.csv",
            "a/b/LPT3.x.y",
            "seeds/CONIN$",
        ] {
            assert!(matches!(parts(path), Err(Refusal::Device(_))), "{path:?}");
        }
        assert_eq!(
            parts("a/./COM2.csv"),
            Err(Refusal::Device("a/COM2.csv".to_owned()))
        );
        for path in [
            "seeds/console.csv",
            "com10.csv",
            "com0.csv",
            "lpt.csv",
            "con_x.csv",
            "nulls/a.csv",
            "a.con.csv",
            "xcom1.csv",
            "com 1.csv",
        ] {
            assert!(parts(path).is_ok(), "{path:?}");
        }
    }

    #[test]
    fn a_colon_after_a_lone_surrogate_is_a_drive() {
        // U+DC80 is the key `\u{D7FF}` and `\u{F0081}`.
        assert_eq!(parts("\u{D7FF}\u{F0081}:x"), Err(Refusal::Outside));
        assert!(parts("\u{D7FF}\u{F0081}x").is_ok());
    }

    #[test]
    fn a_delimiter_is_one_character_that_is_not_a_line_break() {
        assert_eq!(delimiter(Some(";")), ";");
        assert_eq!(delimiter(Some("\t")), "\t");
        assert_eq!(delimiter(Some("é")), "é");
        for odd in [
            None,
            Some(""),
            Some(";;"),
            Some("\n"),
            Some("\r"),
            Some("\0"),
        ] {
            assert_eq!(delimiter(odd), ",");
        }
    }

    #[test]
    fn a_column_type_is_a_name_with_a_precision_and_scale() {
        for good in [
            "varchar",
            "decimal(10,2)",
            "  decimal ( 10 , 2 ) ",
            "double precision",
            "numeric(\u{1c}5)",
            "x(\u{661})",
        ] {
            assert!(column_type(good), "{good:?}");
        }
        for bad in [
            "",
            "a); drop",
            "1abc",
            "decimal(10,2",
            "int\n(3)x",
            "a(1,2,3)",
            "é",
        ] {
            assert!(!column_type(bad), "{bad:?}");
        }
    }

    #[test]
    fn only_a_directory_with_no_pattern_character_is_plain() {
        assert!(plain_directory("/var/tmp/konstruct-seeds-ab_c.d"));
        for odd in [
            "",
            "/tmp/[x]",
            "/tmp/a*b",
            "/tmp/a?b",
            "/tmp/{a,b}",
            "/tmp/a b",
            "/tmp/é",
        ] {
            assert!(!plain_directory(odd), "{odd:?}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_regular_file_is_opened_and_what_is_not_is_refused() {
        use std::os::unix::fs::symlink;
        let outside = Scratch::new("outside");
        outside.file("secret.csv", b"token\n");
        let scratch = Scratch::new("open");
        scratch.file("seeds/ok.csv", b"a\n1\n");
        scratch.file("target", b"x");
        fs::hard_link(scratch.0.join("target"), scratch.0.join("seeds/twin.csv")).unwrap();
        symlink(
            outside.0.join("secret.csv"),
            scratch.0.join("seeds/link.csv"),
        )
        .unwrap();
        symlink(&outside.0, scratch.0.join("away")).unwrap();
        let mut ok = open(&scratch.0, &names(&["seeds", "ok.csv"])).unwrap();
        let mut text = String::new();
        ok.read_to_string(&mut text).unwrap();
        assert_eq!(text, "a\n1\n");
        assert_eq!(
            open(&scratch.0, &names(&["seeds", "link.csv"])).unwrap_err(),
            Failure::NotRegular
        );
        assert!(matches!(
            open(&scratch.0, &names(&["away", "secret.csv"])),
            Err(Failure::System(_, Some(0)))
        ));
        assert_eq!(
            open(&scratch.0, &names(&["seeds", "twin.csv"])).unwrap_err(),
            Failure::HardLink
        );
        assert_eq!(
            open(&scratch.0, &names(&["seeds"])).unwrap_err(),
            Failure::NotRegular
        );
        assert!(matches!(
            open(&scratch.0, &names(&["seeds", "absent.csv"])),
            Err(Failure::System(2, Some(1)))
        ));
        assert!(matches!(
            open(&scratch.0.join("absent"), &names(&["x"])),
            Err(Failure::System(2, None))
        ));
    }

    #[cfg(unix)]
    #[test]
    fn a_fifo_is_never_opened() {
        let scratch = Scratch::new("fifo");
        let made = std::process::Command::new("mkfifo")
            .arg(scratch.0.join("orders.csv"))
            .status();
        if made.is_ok_and(|status| status.success()) {
            assert_eq!(
                open(&scratch.0, &names(&["orders.csv"])).unwrap_err(),
                Failure::NotRegular
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_file_swapped_between_the_look_and_the_open_is_refused() {
        let scratch = Scratch::new("swap");
        scratch.file("a.csv", b"x\n");
        scratch.file("b.csv", b"y\n");
        assert_eq!(
            unix::swapped(&scratch.0.join("a.csv"), &scratch.0.join("b.csv")).unwrap_err(),
            Failure::Changed
        );
    }

    #[test]
    fn a_file_is_read_up_to_its_limit_and_no_further() {
        let scratch = Scratch::new("limit");
        scratch.file("a.csv", b"0123456789");
        let at = |limit| read_limited(File::open(scratch.0.join("a.csv")).unwrap(), limit).unwrap();
        assert_eq!(at(10).as_deref(), Some(&b"0123456789"[..]));
        assert_eq!(at(9), None);
        assert_eq!(at(0), None);
    }

    #[test]
    fn a_copy_stops_at_the_file_limit_and_the_total_and_leaves_nothing_behind() {
        let scratch = Scratch::new("copy");
        scratch.file("a.csv", &vec![b'x'; 3 << 20]);
        let from = || File::open(scratch.0.join("a.csv")).unwrap();
        let to = scratch.0.join("copy.csv");
        assert_eq!(
            copy(from(), &to, 0, 4 << 20, 8 << 20).unwrap(),
            Copied::Done(3 << 20)
        );
        assert_eq!(fs::metadata(&to).unwrap().len(), 3 << 20);
        assert_eq!(
            copy(from(), &to, 6 << 20, 4 << 20, 8 << 20).unwrap(),
            Copied::Total
        );
        assert!(!to.exists());
        assert_eq!(
            copy(from(), &to, 0, 1 << 20, 8 << 20).unwrap(),
            Copied::TooLarge
        );
        assert!(!to.exists());
        assert_eq!(
            copy(from(), &to, 0, (3 << 20) - 1, 1).unwrap(),
            Copied::TooLarge
        );
        assert!(!to.exists());
    }

    #[cfg(unix)]
    #[test]
    fn a_read_that_fails_is_told_from_a_write_that_fails_and_leaves_no_copy() {
        let scratch = Scratch::new("readerror");
        // Reading a directory fails with EISDIR once it is open.
        let from = File::open(&scratch.0).unwrap();
        let to = scratch.0.join("copy.csv");
        assert!(matches!(
            copy(from, &to, 0, 1 << 20, 1 << 20),
            Err(CopyError::Read(_))
        ));
        assert!(!to.exists());
        let kept = File::open(&scratch.0).unwrap();
        assert!(read_limited(kept, 1 << 20).is_err());
        let missing = scratch.0.join("absent").join("copy.csv");
        scratch.file("a.csv", b"x\n");
        assert!(matches!(
            copy(
                File::open(scratch.0.join("a.csv")).unwrap(),
                &missing,
                0,
                9,
                9
            ),
            Err(CopyError::Write(_))
        ));
    }

    #[test]
    fn a_file_larger_than_the_limit_is_refused_before_it_is_read() {
        let scratch = Scratch::new("sizefirst");
        scratch.file("a.csv", b"0123456789");
        // Ten bytes are more than four, and nothing is read to say so.
        let file = File::open(scratch.0.join("a.csv")).unwrap();
        assert_eq!(read_limited(file, 4).unwrap(), None);
    }
}

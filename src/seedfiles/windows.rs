//! Opening a seed file on Windows, where a descriptor cannot open its children: each component is
//! looked at in turn, without following a link or a junction, and the file opened is checked to be
//! the one looked at.
//!
//! A component is looked at through a handle opened for no access and with
//! `FILE_FLAG_OPEN_REPARSE_POINT`, which `GetFileInformationByHandle` then describes: its
//! attributes (a reparse point is a link, a junction or a placeholder), the number of links to it
//! and its identity (volume serial number and file index), the fields Python's `os.stat` calls
//! `st_nlink`, `st_dev` and `st_ino`.

use std::ffi::OsString;
use std::fs::{File, OpenOptions};
use std::io;
use std::os::windows::fs::OpenOptionsExt;
use std::os::windows::io::AsRawHandle;
use std::path::Path;

use windows_sys::Win32::Storage::FileSystem::{
    BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_TYPE_DISK,
    GetFileInformationByHandle, GetFileType,
};

use super::Failure;

/// Read, write and delete sharing: looking at a file stops nothing else from using it.
const SHARE_ALL: u32 = 0x1 | 0x2 | 0x4;

/// What a handle says of its file.
struct Facts {
    /// Whether it is a file on a disk, and not the console, a pipe or a port.
    disk: bool,
    attributes: u32,
    links: u32,
    volume: u32,
    index: u64,
}

fn facts(file: &File) -> io::Result<Facts> {
    // SAFETY: a zeroed BY_HANDLE_FILE_INFORMATION is valid, a plain record of integers.
    let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
    // SAFETY: the handle is open for as long as `file` is, and `info` is the size the call writes.
    let done = unsafe { GetFileInformationByHandle(file.as_raw_handle(), &raw mut info) };
    if done == 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: as above, the handle is open.
    let disk = unsafe { GetFileType(file.as_raw_handle()) } == FILE_TYPE_DISK;
    Ok(Facts {
        disk,
        attributes: info.dwFileAttributes,
        links: info.nNumberOfLinks,
        volume: info.dwVolumeSerialNumber,
        index: (u64::from(info.nFileIndexHigh) << 32) | u64::from(info.nFileIndexLow),
    })
}

fn system(error: &io::Error, at: usize) -> Failure {
    Failure::System(error.raw_os_error().unwrap_or(0), Some(at))
}

/// What is at `path`, not followed if it is a link.
fn look(path: &Path, at: usize) -> Result<Facts, Failure> {
    let handle = OpenOptions::new()
        .access_mode(0)
        .share_mode(SHARE_ALL)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(|e| system(&e, at))?;
    let found = facts(&handle).map_err(|e| system(&e, at))?;
    if found.attributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(Failure::Link(path.to_path_buf()));
    }
    if !found.disk {
        return Err(Failure::NotRegular);
    }
    Ok(found)
}

fn regular(found: &Facts) -> Result<(), Failure> {
    if !found.disk || found.attributes & FILE_ATTRIBUTE_DIRECTORY != 0 {
        return Err(Failure::NotRegular);
    }
    if found.links > 1 {
        return Err(Failure::HardLink);
    }
    Ok(())
}

/// Whether the directories of `root` can be walked as [`open`] walks them.
pub fn walk(root: &Path, directories: &[OsString]) -> Result<(), Failure> {
    let mut path = root.to_path_buf();
    for (at, part) in directories.iter().enumerate() {
        path.push(part);
        look(&path, at)?;
    }
    Ok(())
}

/// The regular file `root/parts`, each component looked at and none a link; the file is looked at
/// before it is opened and again once open, so nothing swapped in between is read.
pub fn open(root: &Path, parts: &[OsString]) -> Result<File, Failure> {
    let mut path = root.to_path_buf();
    let mut before = None;
    for (at, part) in parts.iter().enumerate() {
        path.push(part);
        before = Some(look(&path, at)?);
    }
    let before = before.ok_or(Failure::NotRegular)?;
    regular(&before)?;
    let at = parts.len() - 1;
    let file = OpenOptions::new()
        .read(true)
        .share_mode(SHARE_ALL)
        .open(&path)
        .map_err(|e| system(&e, at))?;
    let after = facts(&file).map_err(|e| system(&e, at))?;
    regular(&after)?;
    if (after.volume, after.index) != (before.volume, before.index) {
        return Err(Failure::Changed);
    }
    Ok(file)
}

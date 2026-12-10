//! The pure computation behind `konstruct.engine.snapshot`: which of a commit's files are written
//! and which links lead to a file, from `git ls-tree`'s listing, which data files hold the data and
//! which hold a pointer to it, and what an existing tree needs done to become the commit's.
//!
//! Nothing here starts a process or touches a file system. The Python module runs git and writes
//! the files, and asks this module what to read and what to write between one step and the next,
//! so that a commit with a hundred thousand files is a few passes over bytes and not a few
//! hundred thousand Python statements.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

#[cfg(feature = "python")]
pub(crate) mod python;
#[cfg(test)]
mod tests;

/// What a Git LFS pointer starts with: the file's text is a pointer to the data, not the data.
pub const LFS_POINTER: &[u8] = b"version https://git-lfs.github.com/spec/v1";
/// The most bytes of a Git LFS pointer, which is a few lines.
const POINTER_SIZE: i128 = 1024;
/// The most links followed to reach a file, as the kernel allows.
const HOPS: usize = 40;
const DATA_SUFFIXES: [&str; 3] = [".csv", ".tsv", ".parquet"];

/// Whether `name` is a path that stays inside the tree it is written to: no empty, `.` or `..`
/// part, and no backslash, which a name on Windows could use to leave it.
pub fn is_safe(name: &[u8]) -> bool {
    !name.is_empty()
        && !name
            .split(|c| *c == b'/')
            .any(|part| matches!(part, b"" | b"." | b"..") || part.contains(&b'\\'))
}

/// Whether the name of a file is a data file's, as Python's `name.lower().endswith(...)` says:
/// the only characters that lower-case to the ASCII of a suffix are ASCII ones.
fn is_data(name: &str) -> bool {
    let bytes = name.as_bytes();
    DATA_SUFFIXES.iter().any(|suffix| {
        bytes.len() >= suffix.len()
            && bytes[bytes.len() - suffix.len()..].eq_ignore_ascii_case(suffix.as_bytes())
    })
}

/// `int(text)` for the bytes of a decimal number as Python reads them, or `None` where it raises
/// `ValueError`. A number too long for 128 bits saturates, which no size git prints reaches.
pub fn py_int(text: &[u8]) -> Option<i128> {
    let (negative, digits) = match text.first() {
        Some(b'-') => (true, &text[1..]),
        Some(b'+') => (false, &text[1..]),
        _ => (false, text),
    };
    if digits.is_empty() || digits[0] == b'_' || digits[digits.len() - 1] == b'_' {
        return None;
    }
    let mut value: i128 = 0;
    let mut after_underscore = false;
    for &c in digits {
        if c == b'_' {
            if after_underscore {
                return None;
            }
            after_underscore = true;
            continue;
        }
        if !c.is_ascii_digit() {
            return None;
        }
        after_underscore = false;
        value = value
            .saturating_mul(10)
            .saturating_add(i128::from(c - b'0'));
    }
    Some(if negative { -value } else { value })
}

/// `repr(bytes)`, for the message of the `ValueError` Python raises for a size that is no number.
pub fn bytes_repr(text: &[u8]) -> String {
    let quote = if text.contains(&b'\'') && !text.contains(&b'"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from("b");
    out.push(quote);
    for &c in text {
        match c {
            b'\\' => out.push_str("\\\\"),
            b'\t' => out.push_str("\\t"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            c if char::from(c) == quote => {
                out.push('\\');
                out.push(quote);
            }
            0x20..=0x7e => out.push(char::from(c)),
            c => out.push_str(&format!("\\x{c:02x}")),
        }
    }
    out.push(quote);
    out
}

/// `posixpath.normpath` of a relative path.
fn normpath(path: &[u8]) -> Vec<u8> {
    let mut parts: Vec<&[u8]> = Vec::new();
    for part in path.split(|c| *c == b'/') {
        if part.is_empty() || part == b"." {
            continue;
        }
        if part != b".." || parts.is_empty() || parts.last() == Some(&b"..".as_slice()) {
            parts.push(part);
        } else {
            parts.pop();
        }
    }
    let joined = parts.join(&b'/');
    if joined.is_empty() {
        b".".to_vec()
    } else {
        joined
    }
}

type Name = Arc<str>;

/// A blob to write, and the names of the files it is written as.
pub type Written = (Vec<u8>, Vec<String>);

/// Where a blob's name is in the listing, which the [`Listing`] keeps whole, so that a hundred
/// thousand blobs are a hundred thousand pairs of numbers and not a hundred thousand allocations.
#[derive(Clone, Copy)]
struct Span(usize, usize);

/// A map that keeps the order its keys were first put in, as a Python `dict` does.
struct Ordered<V> {
    names: Vec<Name>,
    values: Vec<V>,
    index: HashMap<Name, usize>,
}

impl<V> Ordered<V> {
    fn new() -> Self {
        Self {
            names: Vec::new(),
            values: Vec::new(),
            index: HashMap::new(),
        }
    }

    fn insert(&mut self, name: Name, value: V) {
        if let Some(&at) = self.index.get(&name) {
            self.values[at] = value;
        } else {
            self.index.insert(name.clone(), self.names.len());
            self.names.push(name);
            self.values.push(value);
        }
    }

    fn get(&self, name: &str) -> Option<&V> {
        self.index.get(name).map(|&at| &self.values[at])
    }

    fn contains(&self, name: &str) -> bool {
        self.index.contains_key(name)
    }

    fn len(&self) -> usize {
        self.names.len()
    }
}

/// A size in the listing that is not a number.
pub struct NotANumber(pub Vec<u8>);

/// The first four fields of a record's information, split as `bytes.split()` splits, and whether
/// there are exactly four.
fn four(info: &[u8]) -> Option<[(usize, usize); 4]> {
    let mut found = [(0, 0); 4];
    let mut count = 0;
    let mut start = None;
    for (at, c) in info
        .iter()
        .enumerate()
        .chain(std::iter::once((info.len(), &b' ')))
    {
        let space = matches!(c, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c);
        match (start, space) {
            (None, false) => start = Some(at),
            (Some(from), true) => {
                if count == 4 {
                    return None;
                }
                found[count] = (from, at);
                count += 1;
                start = None;
            }
            _ => {}
        }
    }
    (count == 4).then_some(found)
}

/// What `git ls-tree -r -z -l` says a commit holds under a directory, and what is decided from it
/// as the steps of writing the tree go on.
pub struct Listing {
    raw: Vec<u8>,
    scope: String,
    /// Every regular file under the scope, with its blob and its size.
    files: Ordered<(Span, i128)>,
    /// Every link under the scope, with the blob that holds where it leads.
    links: Ordered<Span>,
    /// The files written: those chosen, then each link that leads to a file, with that file's blob.
    kept: Ordered<Span>,
    /// The chosen data files.
    data: Vec<Name>,
    /// The data files small enough to be a pointer, with their blobs.
    small: Ordered<Span>,
    chosen: Ordered<Span>,
}

impl Listing {
    /// Read the listing, keeping the regular files and the links whose names are text and safe
    /// and are under `scope` (a directory with a trailing slash, or empty).
    pub fn read(stdout: &[u8], scope: &str) -> Result<Self, NotANumber> {
        let raw = stdout.to_vec();
        let mut files = Ordered::new();
        let mut links = Ordered::new();
        let mut from = 0;
        while from <= raw.len() {
            let end = raw[from..]
                .iter()
                .position(|c| *c == 0)
                .map_or(raw.len(), |at| from + at);
            let record = &raw[from..end];
            let base = from;
            from = end + 1;
            let (info, name) = match record.iter().position(|c| *c == b'\t') {
                Some(at) => (&record[..at], &record[at + 1..]),
                None => (record, &record[record.len()..]),
            };
            let Some(found) = four(info) else { continue };
            let field = |at: usize| &info[found[at].0..found[at].1];
            if field(1) != b"blob" {
                continue;
            }
            // A name that is not UTF-8 is left out, as every name Konstruct writes or prints is.
            let Ok(name) = std::str::from_utf8(name) else {
                continue;
            };
            if !is_safe(name.as_bytes()) || !name.starts_with(scope) {
                continue;
            }
            let blob = Span(base + found[2].0, base + found[2].1);
            match field(0) {
                b"100644" | b"100755" => {
                    let size = py_int(field(3)).ok_or_else(|| NotANumber(field(3).to_vec()))?;
                    files.insert(Name::from(name), (blob, size));
                }
                b"120000" => links.insert(Name::from(name), blob),
                _ => {}
            }
        }
        Ok(Self {
            raw,
            scope: scope.to_owned(),
            files,
            links,
            kept: Ordered::new(),
            data: Vec::new(),
            small: Ordered::new(),
            chosen: Ordered::new(),
        })
    }

    fn blob(&self, span: Span) -> &[u8] {
        &self.raw[span.0..span.1]
    }

    /// Keep the files `chosen` says to write (it is given each one's path from the directory), in
    /// the order the listing gave them. The kept data files are the ones whose content may be a
    /// pointer, or something a filter stores in its place.
    pub fn keep<E>(&mut self, mut chosen: impl FnMut(&str) -> Result<bool, E>) -> Result<(), E> {
        for at in 0..self.files.len() {
            let name = &self.files.names[at];
            if chosen(&name[self.scope.len()..])? {
                self.kept.insert(name.clone(), self.files.values[at].0);
            }
        }
        self.data = self
            .kept
            .names
            .iter()
            .filter(|name| is_data(name))
            .cloned()
            .collect();
        Ok(())
    }

    /// The kept data files, as paths from the repository's root.
    pub fn data(&self) -> impl Iterator<Item = &str> {
        self.data.iter().map(|name| &**name)
    }

    /// The blobs to read to tell a pointer from data: those of the data files that are small and
    /// that no filter changes, each once, in order.
    pub fn pointers(&mut self, changed: &HashSet<String>) -> Vec<Vec<u8>> {
        self.small = Ordered::new();
        for name in &self.data {
            let size = self.files.get(name).map_or(0, |found| found.1);
            if size <= POINTER_SIZE && !changed.contains(&**name) {
                let blob = self.kept.get(name).copied().unwrap_or(Span(0, 0));
                self.small.insert(name.clone(), blob);
            }
        }
        let mut blobs: Vec<Vec<u8>> = self
            .small
            .values
            .iter()
            .map(|span| self.blob(*span).to_vec())
            .collect();
        blobs.sort();
        blobs.dedup();
        blobs
    }

    /// The files the commit holds, and the data files among them that are not the data: a filter
    /// stores them as other text, or they are a Git LFS pointer. Both as paths from the
    /// directory. `pointer` says whether a blob read starts as a pointer does, or `None` if it was
    /// not read, in which case the blob is the error.
    pub fn settle(
        &mut self,
        changed: &HashSet<String>,
        pointer: impl Fn(&[u8]) -> Option<bool>,
    ) -> Result<(Vec<&str>, Vec<&str>), Vec<u8>> {
        let mut unread: HashSet<&str> = HashSet::new();
        for name in &self.data {
            if changed.contains(&**name) {
                unread.insert(name);
            } else if let Some(span) = self.small.get(name) {
                let blob = &self.raw[span.0..span.1];
                match pointer(blob) {
                    Some(true) => {
                        unread.insert(name);
                    }
                    Some(false) => {}
                    None => return Err(blob.to_vec()),
                }
            }
        }
        let held = self
            .kept
            .names
            .iter()
            .filter(|name| !unread.contains(&***name))
            .map(|name| &name[self.scope.len()..])
            .collect();
        let mut gone: Vec<&str> = unread
            .iter()
            .map(|name| &name[self.scope.len()..])
            .collect();
        gone.sort_unstable();
        Ok((held, gone))
    }

    /// The links `chosen` says to write, and the blobs to read to know where they lead, each once.
    pub fn links<E>(
        &mut self,
        mut chosen: impl FnMut(&str) -> Result<bool, E>,
    ) -> Result<Vec<Vec<u8>>, E> {
        self.chosen = Ordered::new();
        for at in 0..self.links.len() {
            let name = &self.links.names[at];
            if chosen(&name[self.scope.len()..])? {
                self.chosen.insert(name.clone(), self.links.values[at]);
            }
        }
        let mut seen = HashSet::new();
        Ok(self
            .chosen
            .values
            .iter()
            .map(|span| self.blob(*span))
            .filter(|blob| seen.insert(*blob))
            .map(<[u8]>::to_vec)
            .collect())
    }

    /// Write each chosen link as the file it leads to, when it leads to a regular file under the
    /// directory through the commit's own links. `target` gives where a blob says a link leads.
    pub fn follow<E>(
        &mut self,
        mut target: impl FnMut(&[u8]) -> Result<Vec<u8>, E>,
    ) -> Result<(), E> {
        let mut texts: HashMap<&str, Vec<u8>> = HashMap::new();
        for at in 0..self.chosen.len() {
            let blob = &self.raw[self.chosen.values[at].0..self.chosen.values[at].1];
            texts.insert(&self.chosen.names[at], target(blob)?);
        }
        let mut found = Vec::new();
        for name in &self.chosen.names {
            if let Some(file) = self.lead(name, &texts) {
                found.push((
                    name.clone(),
                    self.files.get(&file).map_or(Span(0, 0), |f| f.0),
                ));
            }
        }
        for (name, blob) in found {
            self.kept.insert(name, blob);
        }
        Ok(())
    }

    /// The regular file under the directory that the link `name` leads to through the commit's
    /// own links, or `None` when it leads outside, to a directory, nowhere, or round in a loop.
    fn lead(&self, name: &str, texts: &HashMap<&str, Vec<u8>>) -> Option<String> {
        let mut name = name;
        for _ in 0..HOPS {
            let target = texts.get(name)?;
            if target.first() == Some(&b'/') {
                return None;
            }
            let above = name.rfind('/').map_or("", |at| &name[..at]);
            let mut joined = above.as_bytes().to_vec();
            if !joined.is_empty() {
                joined.push(b'/');
            }
            joined.extend_from_slice(target);
            let resolved = normpath(&joined);
            if !is_safe(&resolved) || !resolved.starts_with(self.scope.as_bytes()) {
                return None;
            }
            // A name that is not text names no file and no link.
            let resolved = String::from_utf8(resolved).ok()?;
            if self.files.contains(&resolved) {
                return Some(resolved);
            }
            let (next, _) = texts.get_key_value(resolved.as_str())?;
            name = next;
        }
        None
    }

    /// What a tree written before needs done to be the commit's: the files it holds that the
    /// commit does not, sorted, and the blobs to write with the files each is written as, in the
    /// order of the blobs and then of the names. `present` is what the tree holds, a name and the
    /// blob it was written from.
    pub fn plan<'a>(&self, present: &HashMap<&'a str, &'a [u8]>) -> (Vec<&'a str>, Vec<Written>) {
        let mut gone: Vec<&str> = present
            .keys()
            .copied()
            .filter(|name| !self.kept.contains(name))
            .collect();
        gone.sort_unstable();
        let mut chosen: Vec<(&[u8], &str)> = self
            .kept
            .names
            .iter()
            .zip(&self.kept.values)
            .map(|(name, span)| (self.blob(*span), &**name))
            .filter(|(blob, name)| present.get(name) != Some(blob))
            .collect();
        chosen.sort_unstable();
        let mut out: Vec<Written> = Vec::new();
        for (blob, name) in chosen {
            match out.last_mut() {
                Some((last, names)) if last == blob => names.push(name.to_owned()),
                _ => out.push((blob.to_vec(), vec![name.to_owned()])),
            }
        }
        (gone, out)
    }
}

/// The names `git check-attr -z filter` gives a value other than `unspecified` or `unset`: its
/// output is a name, an attribute and a value, each ended by a NUL.
pub fn attributes(stdout: &[u8]) -> Vec<String> {
    let fields: Vec<&[u8]> = stdout.split(|c| *c == 0).collect();
    let mut out = Vec::new();
    let mut at = 0;
    while at + 2 < fields.len() {
        if fields[at + 2] != b"unspecified" && fields[at + 2] != b"unset" {
            out.push(String::from_utf8_lossy(fields[at]).into_owned());
        }
        at += 3;
    }
    out
}

//! The crew's business memory (the Rust side of `konstruct.analysis.memory`): a content-addressed
//! store of what the crew found, decided and answered, each item pinned to the facts it rests on,
//! and the invalidation that marks an item stale the moment one of those facts changes.
//!
//! A pin is a key and a digest: `column:<node id>` and the digest of the column's composed formula
//! (`src/facts/formulas.rs`), which covers its whole way to source, so a column reformulated
//! anywhere upstream, or a source moved, changes it; `term:<name>` and the digest of a governed
//! definition; `file:<path>` and the digest of a data file's bytes. An item's id is the SHA-256 of
//! its kind, its body and its pins, written canonically, so the same finding pinned to the same
//! facts is stored once, and the same words pinned to other facts are another item.
//!
//! [`Store::invalidate`] compares every pinned key with its digest now, and [`Store::apply`] takes
//! the changes of a diff; each visits every distinct key once and every pin once, so the work is
//! linear in the size of the store and of the diff. An item that goes stale keeps the exact change
//! that made it so. Items are never rewritten: an object file holds one item's content for good,
//! and `index.json` holds the status of each.
//!
//! The store also keeps the values each metric was observed at, and [`Store::band`] gives the
//! range a new value is expected in, which `konstruct crew watch` uses to tell that a metric moved.

pub mod store;

#[cfg(feature = "python")]
pub mod python;

#[cfg(test)]
mod tests;

pub use store::{
    Change, Entry, Invalidation, Pin, Status, Store, StoreError, canonical, digest_hex,
};

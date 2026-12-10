//! What the crew (`konstruct crew`) may never let out: [`redact`] takes secrets out of a text
//! before it reaches memory, a briefing, `crew.json`, a log or a model, in one pass and in time
//! linear in its length (the `regex` crate's automata never backtrack). What a query may read and
//! the Engineer may edit are the rules of `src/answers/`, which `ask` and `agent` follow too.

pub mod redact;

#[cfg(feature = "python")]
pub mod python;

#[cfg(test)]
mod tests;

pub use redact::redact;

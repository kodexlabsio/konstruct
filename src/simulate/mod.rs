//! `konstruct simulate`: a business decision stated as a change to the raw data, applied to a
//! synthetic twin (`crate::twin`) so that the project's own models can be run before and after.
//!
//! * [`grammar`] reads the text of an intervention into statements, bounded and exact.
//! * [`apply`] makes each statement on the drawn columns of a twin: a factor on a number, a
//!   share of rows taken out with the rows that refer to them, a value replaced for a share of
//!   rows, a date moved, rows added like the rows a condition selects.
//! * [`stats`] compares a metric's value on each baseline twin with its value on the same twin
//!   after the change, and gives the change with an interval across the runs.
//!
//! Nothing here runs SQL or touches a file: the Python side runs the project's models over the
//! twins in a sandboxed DuckDB and hands the numbers back.

pub mod apply;
pub mod grammar;
#[cfg(feature = "python")]
pub(crate) mod python;
pub mod stats;

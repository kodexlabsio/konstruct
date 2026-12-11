//! Deep recursion on a stack of any size: where a reader descends (the renderer of dbt's Jinja
//! into an expression, a block, a macro or a value; the reader of HCL into a block, an expression
//! or an interpolation) it asks for room first, and when the thread's stack is low it continues on
//! one the heap provides. How deep a text may nest is bounded separately, by counters in each
//! reader, so what this costs in memory is bounded too.

/// What must remain of the stack for the code that follows, in bytes.
const RED_ZONE: usize = 48 * 1024;
/// The size of each stack taken from the heap when the thread's runs low.
const SEGMENT: usize = 256 * 1024;

/// Runs `work` with room to descend.
pub fn deeper<T>(work: impl FnOnce() -> T) -> T {
    stacker::maybe_grow(RED_ZONE, SEGMENT, work)
}

/// Runs `work`, `level` deep in a descent, with room to descend. The stack is looked at every
/// [`EVERY`] levels rather than at each, as a few levels take far less than the red zone.
pub fn deeper_at<T>(level: usize, work: impl FnOnce() -> T) -> T {
    if level.is_multiple_of(EVERY) {
        deeper(work)
    } else {
        work()
    }
}

/// How many levels apart [`deeper_at`] looks at the stack.
const EVERY: usize = 8;

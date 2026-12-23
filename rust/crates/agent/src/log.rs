//! Messages on standard error, one per line, as the Python agent writes them.
//! Debug messages are not printed there either.

use std::io::Write;

pub fn emit(message: &str) {
    // A closed standard error must not end the agent.
    let _ = writeln!(std::io::stderr(), "{message}");
}

#[allow(unused_macros)]
macro_rules! info {
    ($($argument:tt)*) => { $crate::log::emit(&format!($($argument)*)) };
}

#[allow(unused_macros)]
macro_rules! warning {
    ($($argument:tt)*) => { $crate::log::emit(&format!($($argument)*)) };
}

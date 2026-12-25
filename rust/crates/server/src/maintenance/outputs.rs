//! Shell output waits here, in this process's memory only, for the call that
//! asked for it. It is handed over once and never written to the database.

use std::collections::HashMap;
use std::sync::{LazyLock, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use crate::time::Micros;

const KEPT: Duration = Duration::from_secs(2 * 60);

static OUTPUTS: LazyLock<Mutex<HashMap<String, (Micros, String)>>> = LazyLock::new(Mutex::default);

fn outputs() -> MutexGuard<'static, HashMap<String, (Micros, String)>> {
    OUTPUTS.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn keep(request_id: &str, text: String, now: Micros) {
    let mut outputs = outputs();
    outputs.retain(|_, (at, _)| now.minus(KEPT) <= *at);
    outputs.insert(request_id.to_owned(), (now, text));
}

pub fn take(request_id: &str) -> Option<String> {
    outputs().remove(request_id).map(|(_, text)| text)
}

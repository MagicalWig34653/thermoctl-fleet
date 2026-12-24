//! Backoff for failed re-authentication that survives restarts (port of
//! `agent/reauth_backoff.py`). An absent or unreadable file means nothing is
//! pending; a present but absurd one means the maximum.

use std::path::Path;

use fleet_protocol::DateTime;
use jiff::{SignedDuration, Timestamp};

use crate::pytext;
use crate::safe_io::{self, StateError};

pub const MIN_BACKOFF_S: f64 = 60.0;
pub const MAX_BACKOFF_S: f64 = 3600.0;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct BackoffState {
    pub next_attempt_at: Timestamp,
    pub interval_s: f64,
}

fn later(at: Timestamp, seconds: f64) -> Timestamp {
    let duration = SignedDuration::try_from_secs_f64(seconds).unwrap_or_default();
    at.checked_add(duration).unwrap_or(Timestamp::MAX)
}

pub fn load_backoff_state(path: &Path, now: Timestamp) -> Option<BackoffState> {
    let raw = safe_io::read_text_safe(path).ok()??;
    let mut next = None;
    let mut interval = None;
    for (key, value) in pytext::splitlines(pytext::strip(&raw))
        .into_iter()
        .filter_map(|line| line.split_once('='))
    {
        match key {
            "next_attempt_at" => next = Some(value),
            "interval_s" => interval = Some(value),
            _ => {}
        }
    }
    let next: DateTime = serde_json::from_value(next?.into()).ok()?;
    let interval_s = pytext::float(interval?)?;
    let latest = later(now, MAX_BACKOFF_S);
    // A time without an offset counts as absurd too.
    match next.instant() {
        Some(next_attempt_at)
            if (0.0..=MAX_BACKOFF_S).contains(&interval_s) && next_attempt_at <= latest =>
        {
            Some(BackoffState {
                next_attempt_at,
                interval_s,
            })
        }
        _ => Some(BackoffState {
            next_attempt_at: latest,
            interval_s: MAX_BACKOFF_S,
        }),
    }
}

/// Doubles the pending interval, or starts at the minimum.
pub fn record_failure(path: &Path, now: Timestamp) -> Result<BackoffState, StateError> {
    let interval_s = load_backoff_state(path, now).map_or(MIN_BACKOFF_S, |previous| {
        (previous.interval_s * 2.0).min(MAX_BACKOFF_S)
    });
    let state = BackoffState {
        next_attempt_at: later(now, interval_s),
        interval_s,
    };
    let text = format!(
        "next_attempt_at={}\ninterval_s={interval_s:?}\n",
        pytext::isoformat(state.next_attempt_at)
    );
    safe_io::write_bytes_safe(path, text.as_bytes(), 0o600)?;
    Ok(state)
}

pub fn record_success(path: &Path) -> Result<(), StateError> {
    match std::fs::remove_file(path) {
        Err(error) if error.kind() != std::io::ErrorKind::NotFound => Err(error.into()),
        _ => Ok(()),
    }
}

pub fn wait_if_needed(path: &Path, now: Timestamp, sleep: &mut dyn FnMut(f64)) {
    let Some(state) = load_backoff_state(path, now) else {
        return;
    };
    let remaining = state.next_attempt_at.duration_since(now).as_secs_f64();
    let remaining = remaining.clamp(0.0, MAX_BACKOFF_S);
    if remaining > 0.0 {
        sleep(remaining);
    }
}

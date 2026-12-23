//! The decisions of section 17, steps 3-6. The container runtime and the clock are seams.
//! Deadlines are anchored to the state file's `since` and therefore use the wall clock.

use crate::state::{State, read_health};
use std::io::Write;
use std::path::Path;
use std::time::Duration;

const HEALTH_POLL_INTERVAL: Duration = Duration::from_secs(5);
/// A new revision has this long after `since` to report for the first time.
const HEALTH_DEADLINE: i64 = 10 * 60;
const MAX_RESTARTS: i64 = 3;
/// An older report counts as silence (section 22.3).
const HEALTH_STALE_AFTER: i128 = 120 * SECOND;
const SECOND: i128 = 1_000_000_000;
const UNIX_TO_GO: i64 = 62_135_596_800;

pub struct Status {
    pub running: bool,
    pub digest: Vec<u8>,
    pub restarts: i64,
}

pub trait Runtime {
    fn start(&mut self, digest: &[u8]) -> Result<(), String>;
    fn status(&mut self) -> Result<Status, String>;
}

pub trait Clock {
    /// Nanoseconds on the scale of `at`.
    fn now(&mut self) -> i128;
    fn sleep(&mut self, d: Duration);
}

#[derive(Debug, PartialEq)]
pub enum Outcome {
    Ok,
    RolledBack,
}

/// Go's time.Unix, including its wrap-around for absurd values.
pub fn at(unix: i64) -> i128 {
    i128::from(unix.wrapping_add(UNIX_TO_GO)) * SECOND
}

/// None once a fresh report for the desired digest is there, otherwise why to roll back.
pub fn await_health(
    rt: &mut impl Runtime,
    health_path: &Path,
    s: &State,
    clock: &mut impl Clock,
) -> Result<Option<&'static str>, String> {
    let since = s.since.wrapping_add(UNIX_TO_GO);
    let deadline = i128::from(since.saturating_add(HEALTH_DEADLINE)) * SECOND;
    loop {
        let status = rt.status();
        let status = status.map_err(|e| format!("checking restart count: {e}"))?;
        if status.restarts >= MAX_RESTARTS {
            return Ok(Some("the container restarted three times in a row"));
        }
        if let Ok(h) = read_health(health_path)
            && h.digest == s.desired
            && h.timestamp >= s.since
            && clock.now() - at(h.timestamp) <= HEALTH_STALE_AFTER
        {
            return Ok(None);
        }
        if clock.now() >= deadline {
            return Ok(Some(
                "no health report for the new digest within the deadline",
            ));
        }
        clock.sleep(HEALTH_POLL_INTERVAL);
    }
}

pub fn roll_back_to_proven(
    rt: &mut impl Runtime,
    s: &State,
    reason: &str,
    log: &mut impl Write,
) -> Result<(), String> {
    if s.proven.is_empty() {
        return Err("no proven digest present -- sign of a faulty delivery, see docs/specification.md section 22.5".into());
    }
    let proven = String::from_utf8_lossy(&s.proven);
    rt.start(&s.proven)
        .map_err(|e| format!("rolling back to {}: {e}", crate::quote(&s.proven)))?;
    let _ = writeln!(log, "thermoctl-watchdog: rolled back to {proven}: {reason}");
    Ok(())
}

/// One pass. `RolledBack` also covers a rollback that was attempted and failed.
pub fn reconcile(
    rt: &mut impl Runtime,
    s: &State,
    health_path: &Path,
    clock: &mut impl Clock,
    log: &mut impl Write,
) -> (Outcome, Result<(), String>) {
    let status = match rt.status() {
        Ok(status) => status,
        Err(e) => {
            let e = format!("checking whether the agent is running: {e}");
            return (Outcome::Ok, Err(e));
        }
    };
    if !status.running {
        if let Err(e) = rt.start(&s.desired) {
            let e = format!("starting digest {}: {e}", crate::quote(&s.desired));
            return (Outcome::Ok, Err(e));
        }
    } else if status.digest != s.desired {
        return (Outcome::Ok, Ok(()));
    }
    if s.desired == s.proven {
        return (Outcome::Ok, Ok(()));
    }
    match await_health(rt, health_path, s, clock) {
        Ok(None) => (Outcome::Ok, Ok(())),
        Ok(Some(reason)) => (Outcome::RolledBack, roll_back_to_proven(rt, s, reason, log)),
        Err(e) => (Outcome::Ok, Err(e)),
    }
}

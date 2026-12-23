//! The blink patterns of section 23.2. A periodic report older than `stale_after`, or from
//! the future, counts as unknown.

use crate::inputs::{AgentStatus, HealthReport, RegistrationStatus, WatchdogState};
use crate::sysfs::Pattern;

const UNIX_TO_GO: i64 = 62_135_596_800;

pub struct Inputs {
    /// Nanoseconds on the scale of `at`.
    pub now: i128,
    /// Nanoseconds.
    pub stale_after: i64,
    pub state: Option<WatchdogState>,
    pub health: Option<HealthReport>,
    pub registration: Option<RegistrationStatus>,
    pub agent_status: Option<AgentStatus>,
}

/// Go's time.Unix, including its wrap-around for absurd values.
pub fn at(unix: i64) -> i128 {
    i128::from(unix.wrapping_add(UNIX_TO_GO)) * 1_000_000_000
}

impl Inputs {
    fn fresh(&self, timestamp: i64) -> bool {
        // Go's Time.Sub saturates.
        let age = (self.now - at(timestamp)).clamp(i64::MIN.into(), i64::MAX.into());
        age >= 0 && age <= i128::from(self.stale_after)
    }

    /// The watchdog's own judgement, rebuilt from its files.
    fn agent_healthy(&self) -> bool {
        let (Some(state), Some(health)) = (&self.state, &self.health) else {
            return false;
        };
        self.fresh(health.timestamp)
            && health.digest == state.desired
            && health.timestamp >= state.since
    }

    fn fresh_agent_status(&self) -> Option<&AgentStatus> {
        self.agent_status
            .as_ref()
            .filter(|a| self.fresh(a.timestamp))
    }
}

/// LED 1.
pub fn decide_device(i: &Inputs) -> Pattern {
    let registration = i.registration.as_ref();
    if registration.is_some_and(|r| r.status == b"waiting_for_assignment") {
        return Pattern::FastBlink;
    }
    match i.fresh_agent_status() {
        Some(a) if i.agent_healthy() && a.cloud_contact == b"lost" => Pattern::TwoShortBlinks,
        Some(_) if i.agent_healthy() => Pattern::SteadyOn,
        _ => Pattern::SlowBlink,
    }
}

/// LED 2: only what the agent itself reports.
pub fn decide_system(i: &Inputs) -> Pattern {
    match i.fresh_agent_status() {
        None => Pattern::SlowBlink,
        Some(a) if a.control == b"stalled" => Pattern::SteadyOn,
        Some(a) if a.fault == b"open" => Pattern::SlowBlink,
        Some(_) => Pattern::Off,
    }
}

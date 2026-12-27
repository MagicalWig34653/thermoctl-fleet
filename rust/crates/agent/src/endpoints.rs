//! Primary and fallback fleet address (port of `agent/endpoints.py`, whose
//! module text holds the switching rules). Both addresses come from the local
//! registration file and are checked equally strictly.

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use fleet_protocol::AgentRegistrationFile;
use fleet_protocol::heartbeat::{FleetPath, FleetPathReport, PathState};
use reqwest::Url;

use crate::http::{Client, InvalidFleetAddress, Request, Trust, parse_fleet_address};
use crate::sync::{Event, lock};

/// The answer of a proxy in front of a dead service. Anything else came from
/// the service itself, so the path works.
const PATH_FAILURE_STATUS: [u16; 3] = [502, 503, 504];
const HEALTH_PATH: &str = "/healthz";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PathRole {
    Primary,
    Fallback,
}

impl PathRole {
    fn other(self) -> Self {
        match self {
            Self::Primary => Self::Fallback,
            Self::Fallback => Self::Primary,
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Primary => "primary",
            Self::Fallback => "fallback",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PathConfig {
    pub address: String,
}

impl PathConfig {
    pub fn new(address: &str) -> Self {
        Self {
            address: address.to_owned(),
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct FailoverPolicy {
    pub failure_threshold: u32,
    pub probe_timeout_s: f64,
    pub return_probe_interval_s: f64,
    pub return_successes: u32,
    pub min_fallback_dwell_s: f64,
    pub standby_probe_interval_s: f64,
}

impl Default for FailoverPolicy {
    fn default() -> Self {
        Self {
            failure_threshold: 3,
            probe_timeout_s: 5.0,
            return_probe_interval_s: 60.0,
            return_successes: 3,
            min_fallback_dwell_s: 300.0,
            standby_probe_interval_s: 900.0,
        }
    }
}

pub type Clock = Box<dyn Fn() -> f64 + Send + Sync>;
pub type Probe = Box<dyn Fn(&PathConfig) -> bool + Send + Sync>;

struct State {
    active: PathRole,
    failures: u32,
    /// Indexed by `PathRole`.
    paths: [PathState; 2],
    on_fallback_since: f64,
    last_return_probe: f64,
    return_successes: u32,
    last_standby_probe: Option<f64>,
}

pub struct FleetConnection {
    primary: (PathConfig, Url),
    fallback: Option<(PathConfig, Url)>,
    policy: FailoverPolicy,
    trust: Trust,
    clock: Clock,
    probe: Probe,
    state: Mutex<State>,
}

/// `GET /healthz`, checked like any other request.
fn http_probe(trust: Trust, timeout: f64) -> Probe {
    Box::new(move |path| {
        let timeout = Duration::try_from_secs_f64(timeout).unwrap_or(crate::http::DEFAULT_TIMEOUT);
        Client::new(&path.address, trust.clone()).is_ok_and(|client| {
            client
                .with_timeout(timeout)
                .send(Request::get(HEALTH_PATH))
                .is_ok_and(|response| response.status == 200)
        })
    })
}

fn monotonic() -> Clock {
    let start = Instant::now();
    Box::new(move || start.elapsed().as_secs_f64())
}

impl FleetConnection {
    fn build(
        primary: PathConfig,
        fallback: Option<PathConfig>,
        policy: FailoverPolicy,
        trust: Trust,
        clock: Clock,
        probe: Probe,
    ) -> Result<Arc<Self>, InvalidFleetAddress> {
        let primary_url = parse_fleet_address(&primary.address)?;
        let fallback = match fallback {
            None => None,
            Some(config) => {
                let url = parse_fleet_address(&config.address)?;
                if url.host_str() == primary_url.host_str() {
                    return Err(InvalidFleetAddress(
                        "the fallback address must be on a different host than the primary -- \
                         the same host is not an independent path."
                            .into(),
                    ));
                }
                if url.path().trim_end_matches('/') != primary_url.path().trim_end_matches('/') {
                    return Err(InvalidFleetAddress(
                        "the fallback address must have the same path prefix as the primary."
                            .into(),
                    ));
                }
                Some((config, url))
            }
        };
        Ok(Arc::new(Self {
            primary: (primary, primary_url),
            fallback,
            policy,
            trust,
            clock,
            probe,
            state: Mutex::new(State {
                active: PathRole::Primary,
                failures: 0,
                paths: [PathState::Unknown; 2],
                on_fallback_since: 0.0,
                last_return_probe: 0.0,
                return_successes: 0,
                last_standby_probe: None,
            }),
        }))
    }

    pub fn with(
        primary: PathConfig,
        fallback: Option<PathConfig>,
        policy: FailoverPolicy,
        clock: Clock,
        probe: Probe,
    ) -> Result<Arc<Self>, InvalidFleetAddress> {
        Self::build(primary, fallback, policy, Trust::System, clock, probe)
    }

    pub fn new(
        primary: PathConfig,
        fallback: Option<PathConfig>,
    ) -> Result<Arc<Self>, InvalidFleetAddress> {
        let policy = FailoverPolicy::default();
        let probe = http_probe(Trust::System, policy.probe_timeout_s);
        Self::build(primary, fallback, policy, Trust::System, monotonic(), probe)
    }

    pub fn from_addresses(
        primary: &str,
        fallback: Option<&str>,
        trust: Trust,
    ) -> Result<Arc<Self>, InvalidFleetAddress> {
        let policy = FailoverPolicy::default();
        let probe = http_probe(trust.clone(), policy.probe_timeout_s);
        Self::build(
            PathConfig::new(primary),
            fallback.map(PathConfig::new),
            policy,
            trust,
            monotonic(),
            probe,
        )
    }

    pub fn from_registration(
        config: &AgentRegistrationFile,
    ) -> Result<Arc<Self>, InvalidFleetAddress> {
        Self::from_addresses(
            &config.fleet_address,
            config.fallback_fleet_address.as_deref(),
            Trust::System,
        )
    }

    pub fn trust(&self) -> &Trust {
        &self.trust
    }

    fn path(&self, role: PathRole) -> Option<&(PathConfig, Url)> {
        match role {
            PathRole::Primary => Some(&self.primary),
            PathRole::Fallback => self.fallback.as_ref(),
        }
    }

    pub fn active(&self) -> PathRole {
        lock(&self.state).active
    }

    /// Where the next request goes.
    pub fn route(&self) -> (PathRole, Url) {
        let role = self.active();
        let url = &self.path(role).unwrap_or(&self.primary).1;
        (role, url.clone())
    }

    /// The outcome of a request: `None` for no answer at all.
    pub fn record(&self, role: PathRole, status: Option<u16>) {
        match status {
            Some(status) if !PATH_FAILURE_STATUS.contains(&status) => self.record_success(role),
            _ => self.record_failure(role),
        }
    }

    /// What the heartbeat's `fleet_path` field carries.
    pub fn report(&self) -> FleetPathReport {
        let state = lock(&self.state);
        FleetPathReport {
            active: match state.active {
                PathRole::Primary => FleetPath::Primary,
                PathRole::Fallback => FleetPath::Fallback,
            },
            primary: state.paths[PathRole::Primary as usize],
            fallback: self
                .fallback
                .is_some()
                .then_some(state.paths[PathRole::Fallback as usize]),
        }
    }

    fn switch_to(&self, state: &mut State, role: PathRole) {
        let now = (self.clock)();
        warning!("Fleet path switched to the {} address.", role.name());
        state.active = role;
        state.failures = 0;
        state.return_successes = 0;
        state.on_fallback_since = now;
        state.last_return_probe = now;
    }

    fn set_state(state: &mut State, role: PathRole, healthy: bool) {
        state.paths[role as usize] = if healthy {
            PathState::Ok
        } else {
            PathState::Failing
        };
    }

    pub fn record_success(&self, role: PathRole) {
        let mut state = lock(&self.state);
        // A request routed before a switch says nothing about the new path.
        if role == state.active {
            state.failures = 0;
            Self::set_state(&mut state, role, true);
        }
    }

    pub fn record_failure(&self, role: PathRole) {
        let standby = role.other();
        {
            let mut state = lock(&self.state);
            if role != state.active {
                return;
            }
            state.failures += 1;
            if state.failures < self.policy.failure_threshold {
                return;
            }
            // A dead standby is probed again only after another full
            // threshold of failures.
            state.failures = 0;
            Self::set_state(&mut state, role, false);
        }
        let Some((target, _)) = self.path(standby) else {
            return;
        };
        let healthy = (self.probe)(target);
        let mut state = lock(&self.state);
        if state.active != role {
            return;
        }
        Self::set_state(&mut state, standby, healthy);
        if standby == PathRole::Fallback {
            state.last_standby_probe = Some((self.clock)());
        }
        if healthy {
            self.switch_to(&mut state, standby);
        }
    }

    /// One tick of the scheduled checks: the way back to the primary, the
    /// standby probe. Probes only when due.
    pub fn maintenance(&self) {
        let Some((fallback, _)) = &self.fallback else {
            return;
        };
        let (active, role, target) = {
            let state = lock(&self.state);
            let now = (self.clock)();
            if state.active == PathRole::Primary {
                if state
                    .last_standby_probe
                    .is_some_and(|last| now - last < self.policy.standby_probe_interval_s)
                {
                    return;
                }
                (state.active, PathRole::Fallback, fallback)
            } else {
                if now - state.last_return_probe < self.policy.return_probe_interval_s {
                    return;
                }
                (state.active, PathRole::Primary, &self.primary.0)
            }
        };
        let healthy = (self.probe)(target);
        let mut state = lock(&self.state);
        if state.active != active {
            return;
        }
        let now = (self.clock)();
        Self::set_state(&mut state, role, healthy);
        if active == PathRole::Primary {
            state.last_standby_probe = Some(now);
            return;
        }
        state.last_return_probe = now;
        state.return_successes = if healthy {
            state.return_successes + 1
        } else {
            0
        };
        if state.return_successes >= self.policy.return_successes
            && now - state.on_fallback_since >= self.policy.min_fallback_dwell_s
        {
            self.switch_to(&mut state, PathRole::Primary);
        }
    }

    /// The path to start on: a restart during an outage must not need three
    /// failed requests first.
    pub fn select_initial_path(&self) {
        let Some((fallback, _)) = &self.fallback else {
            return;
        };
        let primary_ok = (self.probe)(&self.primary.0);
        Self::set_state(&mut lock(&self.state), PathRole::Primary, primary_ok);
        if primary_ok {
            return;
        }
        let fallback_ok = (self.probe)(fallback);
        let mut state = lock(&self.state);
        Self::set_state(&mut state, PathRole::Fallback, fallback_ok);
        state.last_standby_probe = Some((self.clock)());
        if fallback_ok && state.active == PathRole::Primary {
            self.switch_to(&mut state, PathRole::Fallback);
        }
    }

    /// Runs `maintenance` every `tick_s` until `stop` is set.
    pub fn run_maintenance(&self, stop: &Event, tick_s: f64) {
        let tick = Duration::try_from_secs_f64(tick_s).unwrap_or(Duration::from_secs(5));
        loop {
            self.maintenance();
            if stop.wait(tick) {
                return;
            }
        }
    }
}

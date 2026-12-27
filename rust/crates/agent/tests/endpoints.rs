//! Port of `tests/test_agent_endpoints.py`.

mod common;

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use common::tls::{Authority, Reply, Server};
use fleet_agent::endpoints::{FailoverPolicy, FleetConnection, PathConfig, PathRole};
use fleet_agent::http::{Client, Request, Trust};
use fleet_agent::sync::Event;
use fleet_protocol::heartbeat::{FleetPath, PathState};

const PRIMARY: &str = "https://primary.example";
const FALLBACK: &str = "https://fallback.example";

struct Fixture {
    connection: Arc<FleetConnection>,
    clock: Arc<AtomicU64>,
    healthy: Arc<Mutex<[bool; 2]>>,
    probes: Arc<Mutex<Vec<PathRole>>>,
}

impl Fixture {
    fn new() -> Self {
        Self::build(true)
    }

    fn build(with_fallback: bool) -> Self {
        let clock = Arc::new(AtomicU64::new(1000));
        let healthy = Arc::new(Mutex::new([true, true]));
        let probes = Arc::new(Mutex::new(Vec::new()));
        let (time, table, calls) = (clock.clone(), healthy.clone(), probes.clone());
        let connection = FleetConnection::with(
            PathConfig::new(PRIMARY),
            with_fallback.then(|| PathConfig::new(FALLBACK)),
            FailoverPolicy::default(),
            Box::new(move || time.load(Ordering::SeqCst) as f64),
            Box::new(move |path: &PathConfig| {
                let role = if path.address == PRIMARY {
                    PathRole::Primary
                } else {
                    PathRole::Fallback
                };
                calls.lock().unwrap().push(role);
                table.lock().unwrap()[usize::from(role == PathRole::Fallback)]
            }),
        )
        .unwrap();
        Self {
            connection,
            clock,
            healthy,
            probes,
        }
    }

    fn fail(&self, role: PathRole, times: u32) {
        for _ in 0..times {
            self.connection.record_failure(role);
        }
    }

    fn advance(&self, seconds: u64) {
        self.clock.fetch_add(seconds, Ordering::SeqCst);
    }

    fn probes(&self) -> Vec<PathRole> {
        std::mem::take(&mut self.probes.lock().unwrap())
    }

    fn set(&self, primary: bool, fallback: bool) {
        *self.healthy.lock().unwrap() = [primary, fallback];
    }

    fn on_fallback() -> Self {
        let fixture = Self::new();
        fixture.set(false, true);
        fixture.fail(PathRole::Primary, 3);
        fixture.probes();
        fixture
    }
}

use PathRole::{Fallback, Primary};

#[test]
fn bad_addresses_are_refused_at_construction() {
    let build = |fallback: &str| {
        FleetConnection::new(
            PathConfig::new("https://primary.example/api"),
            Some(PathConfig::new(fallback)),
        )
    };
    assert!(build("http://fallback.example/api").is_err());
    assert!(build("https://PRIMARY.example/api").is_err());
    assert!(build("https://fallback.example/other").is_err());
    assert!(build("https://fallback.example/api/").is_ok());
}

#[test]
fn switching_needs_three_failures_and_a_good_probe() {
    let fixture = Fixture::new();
    let report = fixture.connection.report();
    assert_eq!(report.active, FleetPath::Primary);
    assert_eq!(report.primary, PathState::Unknown);
    assert_eq!(report.fallback, Some(PathState::Unknown));

    fixture.fail(Primary, 2);
    fixture.connection.record_success(Primary);
    fixture.fail(Primary, 2);
    assert_eq!(fixture.connection.active(), Primary);
    assert!(fixture.probes().is_empty());
    fixture.fail(Primary, 1);
    assert_eq!(fixture.probes(), [Fallback]);
    assert_eq!(fixture.connection.active(), Fallback);
    // A request routed before the switch says nothing about the new path.
    fixture.fail(Primary, 9);
    assert_eq!(fixture.connection.active(), Fallback);
}

#[test]
fn a_dead_fallback_is_not_used_and_not_probed_on_every_failure() {
    let fixture = Fixture::new();
    fixture.set(false, false);
    fixture.fail(Primary, 3);
    assert_eq!(fixture.connection.active(), Primary);
    fixture.fail(Primary, 2);
    assert_eq!(fixture.probes(), [Fallback]);
    fixture.fail(Primary, 1);
    assert_eq!(fixture.probes(), [Fallback]);
    let report = fixture.connection.report();
    assert_eq!(report.primary, PathState::Failing);
    assert_eq!(report.fallback, Some(PathState::Failing));
}

#[test]
fn a_single_path_never_switches_or_probes() {
    let fixture = Fixture::build(false);
    fixture.fail(Primary, 10);
    fixture.connection.maintenance();
    fixture.connection.select_initial_path();
    assert_eq!(fixture.connection.active(), Primary);
    assert!(fixture.probes().is_empty());
    assert_eq!(fixture.connection.report().fallback, None);
}

#[test]
fn a_failing_fallback_is_left_at_once() {
    let fixture = Fixture::on_fallback();
    fixture.set(true, false);
    fixture.fail(Fallback, 3);
    assert_eq!(fixture.connection.active(), Primary);
}

#[test]
fn the_way_back_needs_three_good_probes_and_the_dwell_time() {
    let fixture = Fixture::on_fallback();
    fixture.set(true, true);
    fixture.advance(59);
    fixture.connection.maintenance();
    assert!(fixture.probes().is_empty());
    for _ in 0..3 {
        fixture.advance(60);
        fixture.connection.maintenance();
    }
    assert_eq!(fixture.probes(), [Primary, Primary, Primary]);
    // Only 239 seconds on the fallback so far.
    assert_eq!(fixture.connection.active(), Fallback);
    fixture.advance(61);
    fixture.connection.maintenance();
    assert_eq!(fixture.connection.active(), Primary);
    fixture.fail(Primary, 2);
    assert_eq!(fixture.connection.active(), Primary);
}

#[test]
fn one_failed_return_probe_restarts_the_count() {
    let fixture = Fixture::on_fallback();
    fixture.advance(1000);
    for good in [true, true, false, true, true] {
        fixture.set(good, true);
        fixture.advance(60);
        fixture.connection.maintenance();
        assert_eq!(fixture.connection.active(), Fallback);
    }
    fixture.advance(60);
    fixture.connection.maintenance();
    assert_eq!(fixture.connection.active(), Primary);
}

#[test]
fn the_standby_is_probed_at_once_and_then_every_15_minutes() {
    let fixture = Fixture::new();
    fixture.set(true, false);
    fixture.connection.maintenance();
    fixture.advance(899);
    fixture.connection.maintenance();
    assert_eq!(fixture.probes(), [Fallback]);
    assert_eq!(
        fixture.connection.report().fallback,
        Some(PathState::Failing)
    );
    fixture.advance(1);
    fixture.connection.maintenance();
    assert_eq!(fixture.probes(), [Fallback]);
}

#[test]
fn the_initial_path_is_the_one_that_answers() {
    for (primary, fallback, expected, probes) in [
        (true, true, Primary, vec![Primary]),
        (false, true, Fallback, vec![Primary, Fallback]),
        (false, false, Primary, vec![Primary, Fallback]),
    ] {
        let fixture = Fixture::new();
        fixture.set(primary, fallback);
        fixture.connection.select_initial_path();
        assert_eq!(fixture.connection.active(), expected);
        assert_eq!(fixture.probes(), probes);
    }
}

#[test]
fn run_maintenance_stops_when_asked() {
    let fixture = Fixture::new();
    let stop = Event::new();
    stop.set();
    fixture.connection.run_maintenance(&stop, 5.0);
    assert_eq!(fixture.probes(), [Fallback]);
}

#[test]
fn requests_follow_the_active_path_and_count_outcomes() {
    let authority = Authority::new();
    let primary = Server::start(authority.leaf("127.0.0.1", 2040), |request| {
        match request.target.as_str() {
            "/unauthorized" => Reply::new(401),
            _ => Reply::new(503),
        }
    });
    let fallback = Server::start(authority.leaf("localhost", 2040), |_| Reply::new(200));
    let address = format!("https://localhost:{}", fallback.address.port());
    let trust = Trust::Only(authority.pem.clone());
    let connection =
        FleetConnection::from_addresses(&primary.url(), Some(&address), trust).unwrap();
    let client = Client::following(connection.clone()).unwrap();
    client.set_bearer(Some("test-token"));

    for _ in 0..5 {
        client.send(Request::get("/unauthorized")).unwrap();
    }
    assert_eq!(connection.active(), Primary);
    for _ in 0..3 {
        assert_eq!(client.send(Request::get("/x")).unwrap().status, 503);
    }
    assert_eq!(connection.active(), Fallback);
    assert_eq!(client.send(Request::get("/x")).unwrap().status, 200);
    let last = fallback.seen().pop().unwrap();
    assert_eq!(last.header("authorization"), Some("Bearer test-token"));
    assert!(last.header("host").unwrap().starts_with("localhost:"));
    // A second client shares the switching state.
    let other = Client::following(connection.clone()).unwrap();
    assert_eq!(other.send(Request::get("/x")).unwrap().status, 200);
}

//! Ported from `tests/test_agent_reconcile.py`, `..._desired_state_reconciler.py`
//! and `..._loop_desired_state.py`, against a fake container engine.

mod common;

use std::collections::{BTreeMap, BTreeSet};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use age::x25519::Identity;
use common::TempDir;
use common::docker::FakeDocker;
use common::tls::{Authority, Reply, Server};
use fleet_agent::backup::BackupConfig;
use fleet_agent::execute::Context;
use fleet_agent::http::{Client, Trust};
use fleet_agent::reconcile::{self, Inputs, Reconciler};
use fleet_agent::sync::{AgentLock, Event};
use fleet_agent::thermoctl_reader::DiskUsage;
use fleet_agent::{sources, state};
use fleet_protocol::DesiredStateEvent;
use jiff::Zoned;
use jiff::civil::time;
use serde_json::{Value, json};

const NAMES: [(&str, &str); 4] = [
    ("thermoctl", "thermoctl"),
    ("mosquitto", "mosquitto"),
    ("zigbee2mqtt", "zigbee2mqtt"),
    ("agent", "thermoctl-agent"),
];

fn digest(letter: char) -> String {
    format!("sha256:{}", letter.to_string().repeat(64))
}

fn repo(service: &str) -> &'static str {
    sources::allowed_source(service).unwrap()
}

/// Container name to image reference; what the engine would hold.
#[derive(Default)]
struct Engine {
    running: BTreeMap<String, String>,
    healthy: bool,
    /// So many inspections show thermoctl without healthcheck, only just started;
    /// afterwards it has been up for long.
    young_for: usize,
    settled: bool,
    pulls: Vec<String>,
    /// What the engine claims every pulled image is, if not what was asked for.
    foreign_repo_digest: Option<String>,
    /// Containers that are stopped; every other one runs.
    stopped: BTreeSet<String>,
    /// Requests whose target contains this are answered with a 500.
    broken: Option<&'static str>,
    /// The same, for a second kind of request at the same time.
    unreadable: Option<&'static str>,
    /// Removing a container that runs this image fails.
    irremovable: Option<String>,
    /// Whether this file existed when thermoctl was asked to stop.
    record_at_stop: Option<std::path::PathBuf>,
    record_seen: Option<bool>,
}

fn engine() -> (Arc<Mutex<Engine>>, FakeDocker) {
    let engine = Arc::new(Mutex::new(Engine {
        healthy: true,
        ..Engine::default()
    }));
    for (service, container) in NAMES {
        let image = format!("{}@{}", repo(service), digest('a'));
        engine
            .lock()
            .unwrap()
            .running
            .insert(container.into(), image);
    }
    let state = engine.clone();
    let docker = FakeDocker::start(move |seen| {
        let mut engine = state.lock().unwrap();
        let (path, query) = seen.target.split_once('?').unwrap_or((&seen.target, ""));
        if path == "/containers/thermoctl/stop"
            && let Some(record) = engine.record_at_stop.take()
        {
            engine.record_seen = Some(record.exists());
        }
        if engine
            .unreadable
            .is_some_and(|broken| seen.target.contains(broken))
        {
            return Reply::new(500);
        }
        if engine
            .broken
            .is_some_and(|broken| seen.target.contains(broken))
        {
            return Reply::new(500);
        }
        if let Some(name) = path.strip_prefix("/containers/") {
            if let Some(name) = name.strip_suffix("/stop") {
                engine.stopped.insert(name.into());
                return Reply::new(204);
            }
            if let Some(name) = name.strip_suffix("/start") {
                if !engine.running.contains_key(name) {
                    return Reply::new(404);
                }
                engine.stopped.remove(name);
                return Reply::new(204);
            }
            if let Some(name) = name.strip_suffix("/rename") {
                let new = query.strip_prefix("name=").unwrap().to_owned();
                if engine.running.contains_key(&new) {
                    return Reply::new(409);
                }
                let Some(image) = engine.running.remove(name) else {
                    return Reply::new(404);
                };
                if engine.stopped.remove(name) {
                    engine.stopped.insert(new.clone());
                }
                engine.running.insert(new, image);
                return Reply::new(204);
            }
            if seen.method == "DELETE" {
                if engine.running.get(name) == engine.irremovable.as_ref()
                    && engine.irremovable.is_some()
                {
                    return Reply::new(500);
                }
                engine.stopped.remove(name);
                let found = engine.running.remove(name).is_some();
                return Reply::new(if found { 204 } else { 404 });
            }
        }
        if let Some(name) = path
            .strip_prefix("/containers/")
            .and_then(|rest| rest.strip_suffix("/json"))
        {
            let Some(image) = engine.running.get(name) else {
                return Reply::new(404);
            };
            let health = if engine.healthy || image.ends_with(&digest('a')) {
                "healthy"
            } else {
                "unhealthy"
            };
            let mut body = json!({"Image": image, "Config": {"Image": image, "Env": ["A=1"]},
                "HostConfig": {}, "State": {"Running": true, "Health": {"Status": health}}});
            if name == "thermoctl" && engine.young_for > 0 {
                engine.young_for -= 1;
                engine.settled = engine.young_for == 0;
                body["State"] =
                    json!({"Running": true, "StartedAt": jiff::Timestamp::now().to_string()});
            } else if name == "thermoctl" && engine.settled {
                body["State"] = json!({"Running": true, "StartedAt": "2026-01-01T00:00:00Z"});
            }
            return Reply::json(200, &body.to_string());
        }
        if let Some(image) = path
            .strip_prefix("/images/")
            .and_then(|rest| rest.strip_suffix("/json"))
        {
            let held = match &engine.foreign_repo_digest {
                Some(foreign) if !image.ends_with(&digest('a')) => foreign,
                _ => image,
            };
            return Reply::json(200, &json!({"RepoDigests": [held]}).to_string());
        }
        if path == "/images/create" {
            engine.pulls.push(query.to_owned());
            return Reply::json(200, "{}");
        }
        if path == "/containers/create" {
            let name = query.strip_prefix("name=").unwrap().to_owned();
            let body: Value = serde_json::from_slice(&seen.body).unwrap();
            if engine.running.contains_key(&name) {
                return Reply::new(409);
            }
            engine.stopped.insert(name.clone());
            engine
                .running
                .insert(name, body["Image"].as_str().unwrap().to_owned());
            return Reply::json(201, "{}");
        }
        Reply::new(204)
    });
    (engine, docker)
}

fn desired(revision: u64, pilot: bool, digests: &[(&str, char)]) -> DesiredStateEvent {
    let mut services = serde_json::Map::new();
    for (service, _) in NAMES {
        let letter = digests
            .iter()
            .find(|(name, _)| *name == service)
            .map_or('a', |(_, letter)| *letter);
        services.insert(
            service.into(),
            json!({"image": repo(service), "version": "1", "digest": digest(letter)}),
        );
    }
    serde_json::from_value(json!({
        "desired_state": {"revision": revision, "services": services,
            "window": {"from_": "10:00", "until": "16:00", "not_below_outdoor_temp_c": -5.0}},
        "pilot_mode": pilot,
    }))
    .unwrap()
}

/// Every precondition met, and a clock that the waiting moves on.
fn inputs() -> Inputs {
    let elapsed = Arc::new(AtomicUsize::new(0));
    let clock = elapsed.clone();
    Inputs {
        sleep: Box::new(move |seconds| {
            elapsed.fetch_add(seconds as usize, Ordering::Relaxed);
        }),
        now: Box::new(move || {
            let noon: Zoned = "2026-12-23T12:00:00+01:00[Europe/Berlin]".parse().unwrap();
            let waited = i64::try_from(clock.load(Ordering::Relaxed)).unwrap();
            noon.checked_add(jiff::Span::new().seconds(waited)).unwrap()
        }),
        health: Box::new(|| Some("ok".into())),
        outdoor_temp_c: Box::new(|| Some(5.0)),
        disk_usage: Box::new(|| {
            Some(DiskUsage {
                total_bytes: 100,
                used_bytes: 50,
                free_bytes: 50,
            })
        }),
        ..Inputs::default()
    }
}

struct Setup {
    directory: TempDir,
    engine: Arc<Mutex<Engine>>,
    docker: FakeDocker,
    fleet: Server,
    accept_backups: Arc<AtomicBool>,
    reconciler: Reconciler,
    stopped: Arc<AtomicBool>,
}

fn setup() -> Setup {
    let directory = TempDir::new();
    let root = directory.path().to_path_buf();
    let (engine, docker) = engine();
    rusqlite::Connection::open(root.join("db"))
        .unwrap()
        .execute_batch("CREATE TABLE t(v)")
        .unwrap();
    let lines: String = (0..2)
        .map(|_| format!("{}\n", Identity::generate().to_public()))
        .collect();
    std::fs::write(root.join("recipients"), lines).unwrap();
    let authority = Authority::new();
    let accept_backups = Arc::new(AtomicBool::new(true));
    let accept = accept_backups.clone();
    let fleet = Server::start(authority.leaf("127.0.0.1", 2099), move |seen| {
        if !seen.target.starts_with("/v1/backups") {
            Reply::new(204)
        } else if accept.load(Ordering::Relaxed) {
            Reply::json(
                201,
                r#"{"id":"b","kind":"operational_data","received_at":"2026-12-23T10:00:00Z","size_bytes":1,"content_hash":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}"#,
            )
        } else {
            Reply::new(503)
        }
    });
    let client = Client::new(&fleet.url(), Trust::Only(authority.pem.clone())).unwrap();
    let context = Context {
        watchdog_state_path: root.join("state.env"),
        local_log_path: root.join("agent.log"),
        backup: Some(BackupConfig {
            apartment_id: "flat-1".into(),
            agent_version: "0".into(),
            staging_dir: root.join("staging"),
            thermoctl_db_path: root.join("db"),
            zigbee2mqtt_dir: root.join("z2m"),
            recipients_file: root.join("recipients"),
            watchdog_state_path: None,
        }),
        client: Some(Arc::new(client)),
        docker_socket: docker.socket(),
        agent_lock: Arc::new(AgentLock::default()),
        heartbeat: None,
    };
    let mut reconciler = Reconciler::new(
        context,
        root.join("held"),
        root.join("pending_swap.json"),
        root.join("failed_rollback"),
        inputs(),
    );
    let stopped = Arc::new(AtomicBool::new(false));
    let flag = stopped.clone();
    reconciler.self_stop = Box::new(move || flag.store(true, Ordering::Relaxed));
    Setup {
        directory,
        engine,
        docker,
        fleet,
        accept_backups,
        reconciler,
        stopped,
    }
}

impl Setup {
    fn hold(&self, event: &DesiredStateEvent) {
        state::save_held_desired_state(&self.reconciler.held_state_path, event).unwrap();
    }

    fn reports(&self) -> Vec<Value> {
        self.fleet
            .seen()
            .into_iter()
            .filter(|seen| seen.target == "/v1/desired-state/result")
            .map(|seen| serde_json::from_slice(&seen.body).unwrap())
            .collect()
    }

    fn image(&self, container: &str) -> String {
        self.engine.lock().unwrap().running[container].clone()
    }

    fn pulls(&self) -> usize {
        self.engine.lock().unwrap().pulls.len()
    }

    fn attempt(&mut self) -> Value {
        self.reconciler.attempt().unwrap();
        self.reports().pop().unwrap()
    }
}

#[test]
fn without_pilot_mode_or_known_health_nothing_is_touched() {
    let mut setup = setup();
    setup.hold(&desired(1, false, &[("thermoctl", 'b')]));
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .starts_with("pilot_mode is not set")
    );

    setup.hold(&desired(2, true, &[("thermoctl", 'b')]));
    setup.reconciler.inputs = Inputs {
        health: Box::new(|| None),
        ..inputs()
    };
    let report = setup.attempt();
    assert!(report["reason"].as_str().unwrap().contains("(read: None)"));
    setup.reconciler.inputs = Inputs {
        outdoor_temp_c: Box::new(|| None),
        ..inputs()
    };
    assert!(
        setup.attempt()["reason"]
            .as_str()
            .unwrap()
            .starts_with("outdoor temperature could not")
    );
    setup.reconciler.inputs = Inputs {
        outdoor_temp_c: Box::new(|| Some(-6.0)),
        ..inputs()
    };
    assert_eq!(
        setup.attempt()["reason"],
        "outdoor temperature -6.0C is below the update threshold -5.0C."
    );
    setup.reconciler.inputs = Inputs {
        disk_usage: Box::new(|| {
            Some(DiskUsage {
                total_bytes: 100,
                used_bytes: 80,
                free_bytes: 20,
            })
        }),
        ..inputs()
    };
    assert_eq!(
        setup.attempt()["reason"],
        "free disk space 20.0% is at or below the required 20%."
    );
    assert!(setup.docker.seen().is_empty());
    assert!(
        setup
            .fleet
            .seen()
            .iter()
            .all(|seen| !seen.target.starts_with("/v1/backups"))
    );
}

#[test]
fn the_window_may_cross_midnight() {
    let inside = |now, from, until| reconcile::within_window(now, from, until);
    let (ten, four) = (time(10, 0, 0, 0), time(16, 0, 0, 0));
    assert!(inside(ten, ten, four) && inside(four, ten, four));
    assert!(!inside(time(9, 59, 0, 0), ten, four));
    let (late, early) = (time(22, 0, 0, 0), time(6, 0, 0, 0));
    assert!(inside(time(23, 0, 0, 0), late, early) && inside(time(5, 0, 0, 0), late, early));
    assert!(!inside(time(12, 0, 0, 0), late, early));
}

#[test]
fn one_service_is_swapped_per_pass_after_a_backup() {
    let mut setup = setup();
    setup.hold(&desired(
        1,
        true,
        &[("thermoctl", 'b'), ("zigbee2mqtt", 'b')],
    ));
    let report = setup.attempt();
    assert_eq!(report["successful"], true, "{report}");
    assert_eq!(report["service"], "thermoctl");
    assert!(setup.image("thermoctl").ends_with(&digest('b')));
    assert!(setup.image("zigbee2mqtt").ends_with(&digest('a')));
    assert!(
        setup.fleet.seen()[0]
            .target
            .starts_with("/v1/backups?kind=operational_data")
    );
    assert!(!setup.reconciler.pending_swap_path.exists());

    assert_eq!(setup.attempt()["service"], "zigbee2mqtt");
    let report = setup.attempt();
    assert_eq!(report["reason"], "already at the desired revision.");
    assert_eq!(report["service"], Value::Null);

    // Converged: nothing is reported again, and drift is noticed.
    let reported = setup.reports().len();
    setup.reconciler.attempt().unwrap();
    assert_eq!(setup.reports().len(), reported);
    let old = format!("{}@{}", repo("mosquitto"), digest('a'));
    setup.hold(&desired(
        1,
        true,
        &[("thermoctl", 'b'), ("zigbee2mqtt", 'b'), ("mosquitto", 'c')],
    ));
    setup.reconciler.attempt().unwrap();
    assert_ne!(setup.image("mosquitto"), old);
}

#[test]
fn a_failed_backup_or_a_foreign_image_changes_nothing() {
    let mut setup = setup();
    setup.accept_backups.store(false, Ordering::Relaxed);
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("backup before update failed")
    );
    assert_eq!(setup.pulls(), 0);

    setup.accept_backups.store(true, Ordering::Relaxed);
    let mut foreign = serde_json::to_value(desired(2, true, &[("thermoctl", 'b')])).unwrap();
    foreign["desired_state"]["services"]["thermoctl"]["image"] = "evil.example/thermoctl".into();
    let before = setup.fleet.seen().len();
    setup.hold(&serde_json::from_value(foreign).unwrap());
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("does not match the hard-coded source")
    );
    assert_eq!(setup.pulls(), 0);
    assert_eq!(setup.fleet.seen().len(), before + 1, "no backup either");
}

#[test]
fn a_pulled_image_without_the_requested_digest_is_not_used() {
    let mut setup = setup();
    setup.engine.lock().unwrap().foreign_repo_digest =
        Some(format!("{}@{}", repo("thermoctl"), digest('c')));
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    let report = setup.attempt();
    assert_eq!(report["successful"], false, "{report}");
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("RepoDigests does not contain"),
        "{report}"
    );
    assert_eq!(setup.pulls(), 1);
    assert!(setup.image("thermoctl").ends_with(&digest('a')));
    // Nothing but the pull changed anything in the engine.
    assert!(
        setup
            .docker
            .seen()
            .iter()
            .all(|seen| seen.method == "GET" || seen.target.starts_with("/images/create"))
    );
}

#[test]
fn a_running_swap_is_on_disk_while_health_is_awaited() {
    let mut setup = setup();
    setup.engine.lock().unwrap().healthy = false;
    let found = Arc::new(Mutex::new(None));
    let (record, path) = (found.clone(), setup.reconciler.pending_swap_path.clone());
    let base = inputs();
    let since = (base.now)().timestamp().as_second() as f64;
    let sleep = base.sleep;
    setup.reconciler.inputs = Inputs {
        sleep: Box::new(move |seconds| {
            record
                .lock()
                .unwrap()
                .get_or_insert_with(|| state::load_pending_swap(&path).unwrap());
            sleep(seconds);
        }),
        ..base
    };
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    setup.attempt();
    assert_eq!(
        found
            .lock()
            .unwrap()
            .take()
            .expect("health was not awaited"),
        Some(state::PendingSwap {
            service: "thermoctl".into(),
            previous_digest: digest('a'),
            new_digest: digest('b'),
            since,
        })
    );
}

#[test]
fn an_unhealthy_swap_is_rolled_back_and_not_tried_again() {
    let mut setup = setup();
    setup.engine.lock().unwrap().healthy = false;
    setup.hold(&desired(3, true, &[("thermoctl", 'b')]));
    let report = setup.attempt();
    assert_eq!(report["successful"], false);
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("did not report healthy within 900s")
    );
    assert!(setup.image("thermoctl").ends_with(&digest('a')));
    let record = state::load_failed_rollback(&setup.reconciler.failed_rollback_path).unwrap();
    assert_eq!((record.revision, record.digest), (3, digest('b')));

    let pulls = setup.pulls();
    assert!(
        setup.attempt()["reason"]
            .as_str()
            .unwrap()
            .contains("not retried automatically")
    );
    setup.reconciler.attempt().unwrap();
    assert_eq!(setup.pulls(), pulls);
}

#[test]
fn a_swap_left_by_a_restart_keeps_its_deadline() {
    let mut setup = setup();
    setup.engine.lock().unwrap().healthy = false;
    let new = format!("{}@{}", repo("thermoctl"), digest('b'));
    setup
        .engine
        .lock()
        .unwrap()
        .running
        .insert("thermoctl".into(), new);
    let swap = state::PendingSwap {
        service: "thermoctl".into(),
        previous_digest: digest('a'),
        new_digest: digest('b'),
        since: 0.0,
    };
    let path = setup.reconciler.pending_swap_path.clone();
    state::save_pending_swap(&path, Some(&swap)).unwrap();
    setup.hold(&desired(1, false, &[]));
    let report = setup.attempt();
    assert!(report["reason"].as_str().unwrap().contains("rolling back"));
    assert!(setup.image("thermoctl").ends_with(&digest('a')));
    assert!(!path.exists());

    std::fs::write(&path, "{\"service\":\"agent\"}").unwrap();
    // A new revision, so that the rollback above does not block the attempt.
    setup.hold(&desired(2, false, &[]));
    let calls = setup.docker.seen().len();
    assert!(setup.reconciler.attempt().is_err());
    assert_eq!(setup.docker.seen().len(), calls);
}

#[test]
fn without_a_healthcheck_a_container_must_stay_up_for_a_while() {
    let started = Arc::new(Mutex::new(String::new()));
    let shared = started.clone();
    let docker = FakeDocker::start(move |_| {
        let body = json!({"State": {"Running": true, "StartedAt": *shared.lock().unwrap()}});
        Reply::json(200, &body.to_string())
    });
    let client = fleet_agent::docker::Docker::new(&docker.socket()).unwrap();
    let just_now = jiff::Timestamp::now().to_string();
    for (at, healthy) in [
        (just_now.as_str(), false),
        ("garbage", false),
        ("2026-01-01T00:00:00", false),
        ("2026-01-01T00:00:00.123456789Z", true),
    ] {
        at.clone_into(&mut started.lock().unwrap());
        assert_eq!(client.healthy("thermoctl"), Some(healthy), "{at}");
    }
}

#[test]
fn a_resumed_expired_swap_gives_a_just_started_container_time() {
    let mut setup = setup();
    {
        let mut engine = setup.engine.lock().unwrap();
        engine.running.insert("thermoctl".into(), image_of('b'));
        engine.young_for = 2;
    }
    let swap = state::PendingSwap {
        service: "thermoctl".into(),
        previous_digest: digest('a'),
        new_digest: digest('b'),
        since: 0.0,
    };
    let path = setup.reconciler.pending_swap_path.clone();
    state::save_pending_swap(&path, Some(&swap)).unwrap();
    setup.hold(&desired(1, false, &[]));
    assert_eq!(setup.attempt()["reason"], "swap confirmed healthy.");
    setup.assert_runs('b');
}

#[test]
fn the_agent_is_handed_to_the_watchdog_and_stops() {
    let mut setup = setup();
    setup.hold(&desired(1, true, &[("agent", 'b')]));
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("watchdog state file is missing")
    );
    assert!(!setup.stopped.load(Ordering::Relaxed));

    let watchdog = setup.directory.path().join("state.env");
    std::fs::write(&watchdog, format!("desired={0}\nproven={0}\n", digest('a'))).unwrap();
    let report = setup.attempt();
    assert_eq!(report["successful"], true, "{report}");
    assert!(setup.stopped.load(Ordering::Relaxed));
    let written = std::fs::read_to_string(&watchdog).unwrap();
    assert!(written.starts_with(&format!(
        "desired={}\nproven={}\nsince=",
        digest('b'),
        digest('a')
    )));
    assert!(
        setup.image("thermoctl-agent").ends_with(&digest('a')),
        "never recreated"
    );

    // Back after the watchdog rolled it back: not handed over again.
    setup.stopped.store(false, Ordering::Relaxed);
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("already handed to the watchdog")
    );
    assert!(!setup.stopped.load(Ordering::Relaxed));
}

#[test]
fn only_a_newer_revision_replaces_the_held_one() {
    let setup = setup();
    let held = &setup.reconciler.held_state_path;
    let failed = &setup.reconciler.failed_rollback_path;
    let trigger = Event::new();
    let accept = |revision| {
        trigger.clear();
        let event = desired(revision, true, &[]);
        reconcile::accept_desired_state(&event, held, failed, &trigger).unwrap();
        trigger.is_set()
    };
    assert!(accept(5));
    let record = state::FailedRollback {
        revision: 5,
        service: "thermoctl".into(),
        digest: digest('b'),
    };
    state::save_failed_rollback(failed, Some(&record)).unwrap();
    assert!(!accept(4) && !accept(5));
    assert!(failed.exists());
    assert!(accept(6));
    assert!(!failed.exists());
    let now_held = state::load_held_desired_state(held).unwrap();
    assert_eq!(now_held.desired_state.revision, 6);
}

#[test]
fn a_gateway_setting_is_checked_applied_and_undone_if_unhealthy() {
    let mut setup = setup();
    let release = setup.directory.path().join("hosts");
    let with_gateway = |revision| {
        let mut event = serde_json::to_value(desired(revision, true, &[])).unwrap();
        event["desired_state"]["z2m_external"] = json!({"host": "broker.lan"});
        serde_json::from_value::<DesiredStateEvent>(event).unwrap()
    };
    setup.reconciler.inputs = Inputs {
        z2m_hosts_release_path: release.clone(),
        ..inputs()
    };
    setup.hold(&with_gateway(1));
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("configuration rejected"),
        "{report}"
    );

    std::fs::write(&release, "broker.lan\n").unwrap();
    let report = setup.attempt();
    assert_eq!(
        report["reason"], "gateway configuration applied, healthy.",
        "{report}"
    );
    let created: Vec<Value> = setup
        .docker
        .seen()
        .into_iter()
        .filter(|seen| seen.target.starts_with("/containers/create"))
        .map(|seen| serde_json::from_slice(&seen.body).unwrap())
        .collect();
    let env = created[0]["Env"].to_string();
    assert!(env.contains("A=1") && env.contains("broker.lan"), "{env}");
    assert!(setup.image("thermoctl").ends_with(&digest('a')));
}

// Card 903DF6BF: a failed or interrupted swap must not leave thermoctl stopped.

fn image_of(letter: char) -> String {
    format!("{}@{}", repo("thermoctl"), digest(letter))
}

impl Setup {
    fn assert_runs(&self, letter: char) {
        let engine = self.engine.lock().unwrap();
        assert_eq!(engine.running.get("thermoctl"), Some(&image_of(letter)));
        assert!(
            !engine.stopped.contains("thermoctl"),
            "thermoctl is stopped"
        );
        assert!(!engine.running.contains_key("thermoctl-previous"));
    }

    /// What a power cut leaves behind: the record and whatever the engine holds.
    fn cut(&self, containers: &[(&str, char)], new: char) {
        let mut engine = self.engine.lock().unwrap();
        engine.running.remove("thermoctl");
        for (name, letter) in containers {
            engine.running.insert((*name).into(), image_of(*letter));
            engine.stopped.insert((*name).into());
        }
        let swap = state::PendingSwap {
            service: "thermoctl".into(),
            previous_digest: digest('a'),
            new_digest: digest(new),
            since: 0.0,
        };
        state::save_pending_swap(&self.reconciler.pending_swap_path, Some(&swap)).unwrap();
    }
}

#[test]
fn a_swap_that_fails_keeps_the_old_container_running() {
    for broken in ["/containers/create", "/rename?name=thermoctl-previous"] {
        let mut setup = setup();
        setup.engine.lock().unwrap().broken = Some(broken);
        setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
        assert_eq!(setup.attempt()["successful"], false, "{broken}");
        setup.assert_runs('a');
        assert!(!setup.reconciler.pending_swap_path.exists(), "{broken}");
    }
}

#[test]
fn the_started_update_is_on_disk_before_the_container_is_touched() {
    let mut setup = setup();
    setup.engine.lock().unwrap().broken = Some("/thermoctl/stop");
    let path = setup.reconciler.pending_swap_path.clone();
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    setup.engine.lock().unwrap().record_at_stop = Some(path);
    setup.attempt();
    assert_eq!(setup.engine.lock().unwrap().record_seen, Some(true));
}

#[test]
fn a_power_cut_mid_swap_is_settled_after_the_restart() {
    // Removed or renamed away, nothing under the name yet.
    let mut setup = setup();
    setup.hold(&desired(1, false, &[]));
    setup.cut(&[("thermoctl-previous", 'a')], 'b');
    assert_eq!(setup.attempt()["successful"], false);
    setup.assert_runs('a');
    assert!(!setup.reconciler.pending_swap_path.exists());

    // Stopped, not yet renamed.
    setup.cut(&[("thermoctl", 'a')], 'b');
    setup.hold(&desired(2, false, &[]));
    setup.attempt();
    setup.assert_runs('a');
    assert!(!setup.reconciler.pending_swap_path.exists());

    // Created, not yet started.
    setup.cut(&[("thermoctl", 'b'), ("thermoctl-previous", 'a')], 'b');
    setup.hold(&desired(3, false, &[]));
    assert_eq!(setup.attempt()["successful"], true);
    setup.assert_runs('b');
    assert!(!setup.reconciler.pending_swap_path.exists());
}

#[test]
fn a_failed_rollback_is_retried() {
    let mut setup = setup();
    {
        let mut engine = setup.engine.lock().unwrap();
        engine.healthy = false;
        engine.irremovable = Some(image_of('b'));
    }
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("manual intervention required"),
        "{report}"
    );
    assert!(setup.reconciler.pending_swap_path.exists());

    setup.engine.lock().unwrap().irremovable = None;
    setup.reconciler.attempt().unwrap();
    setup.assert_runs('a');
    assert!(!setup.reconciler.pending_swap_path.exists());
}

const PREVIOUS_STATE: &str = "/containers/thermoctl-previous/json";

#[test]
fn an_unanswered_question_never_costs_the_only_container() {
    let mut setup = setup();
    {
        let mut engine = setup.engine.lock().unwrap();
        engine.broken = Some("/rename?name=thermoctl-previous");
        engine.unreadable = Some(PREVIOUS_STATE);
    }
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    assert_eq!(setup.attempt()["successful"], false);
    assert_eq!(setup.image("thermoctl"), image_of('a'));
}

#[test]
fn an_unreadable_kept_container_is_not_a_successful_rollback() {
    let mut setup = setup();
    {
        let mut engine = setup.engine.lock().unwrap();
        engine.healthy = false;
        engine.unreadable = Some(PREVIOUS_STATE);
    }
    setup.hold(&desired(1, true, &[("thermoctl", 'b')]));
    let report = setup.attempt();
    assert!(
        report["reason"]
            .as_str()
            .unwrap()
            .contains("manual intervention required"),
        "{report}"
    );
    assert!(setup.reconciler.pending_swap_path.exists());

    setup.engine.lock().unwrap().unreadable = None;
    setup.reconciler.attempt().unwrap();
    setup.assert_runs('a');
}

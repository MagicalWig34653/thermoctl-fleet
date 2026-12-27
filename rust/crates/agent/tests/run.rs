//! The running agent against a fake fleet: `loop.run` and `_run_agent`.

mod common;

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use common::TempDir;
use common::docker::FakeDocker;
use common::maintenance::{plain_http, signed_request};
use common::tls::{Authority, Reply, Seen, Server};
use ed25519_dalek::SigningKey;
use fleet_agent::cli::{self, Invocation};
use fleet_agent::http::Trust;
use fleet_agent::run::{self, RunError, Settings};
use fleet_agent::sources;
use fleet_agent::sync::Event;
use fleet_protocol::maintenance::encode_signature;
use jiff::{SignedDuration, Timestamp};
use serde_json::{Value, json};

const TOKEN: &str = "agent_flat-1_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";

fn fleet(
    directory: &TempDir,
    handler: impl Fn(&Seen) -> Reply + Send + Sync + 'static,
) -> (Server, Settings) {
    let root = directory.path();
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), handler);
    let words: Vec<String> = ["run", "--apartment-id", "flat-1"]
        .map(str::to_owned)
        .into();
    let Ok(Invocation::Run(mut settings)) = cli::parse(&words, None) else {
        panic!("not a run invocation");
    };
    std::fs::write(
        root.join("registration.json"),
        format!(
            r#"{{"apartment":"flat-1","fleet_address":"{}","registration_code":"code-1234567890","valid_until":"2099-01-01T00:00:00Z","fallback_fleet_address":null}}"#,
            server.url(),
        ),
    )
    .unwrap();
    settings.registration_file = root.join("registration.json");
    settings.data_dir = root.join("data");
    settings.watchdog_state_path = root.join("state.env");
    settings.led_status_path = root.join("led.env");
    settings.health_report_path = root.join("health.env");
    settings.backup_recipients_file = root.join("recipients");
    settings.backup_staging_dir = root.join("staging");
    settings.zigbee_snapshot_path = root.join("zigbee.json");
    settings.thermoctl_url = "http://127.0.0.1:9".into();
    settings.thermoctl_db_path = root.join("db");
    settings.zigbee2mqtt_dir = root.join("z2m");
    settings.restore_staging_dir = root.join("pending-restore");
    settings.restore_mover_status_path = root.join("mover.json");
    settings.trust = Trust::Only(authority.pem.clone());
    settings.docker_socket = root.join("no-docker.sock");
    std::fs::create_dir(&settings.data_dir).unwrap();
    (server, *settings)
}

fn store_token(settings: &Settings) {
    use std::os::unix::fs::PermissionsExt;
    let path = settings.data_dir.join("agent_token");
    std::fs::write(&path, TOKEN).unwrap();
    std::fs::set_permissions(path, PermissionsExt::from_mode(0o600)).unwrap();
}

fn sse(body: &str) -> Reply {
    Reply {
        status: 200,
        headers: vec![("Content-Type".into(), "text/event-stream".into())],
        body: body.as_bytes().to_vec(),
    }
}

/// The command channel of a run that stays up until `done`, then ends it. Gives
/// up after a while, so that the caller's assertion reports what never happened.
fn restart_when(done: impl Fn() -> bool) -> Reply {
    tokio::task::block_in_place(|| {
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while !done() && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }
    });
    sse(concat!(
        "event: command\nid: 1\n",
        r#"data: {"id":"r1","command":"agent_restart","expires_at":"2099-01-01T00:00:00Z","protocol_version":1}"#,
        "\n\n"
    ))
}

/// Runs the agent until fleet got a request whose target starts with `wanted`.
fn run_until_fleet_gets(wanted: &'static str, prepare: impl FnOnce(&Settings)) -> Vec<Seen> {
    let directory = TempDir::new();
    let arrived = Arc::new(Event::new());
    let seen_it = arrived.clone();
    let (server, settings) = fleet(&directory, move |seen| {
        if seen.target.starts_with(wanted) {
            seen_it.set();
        }
        match seen.target.as_str() {
            "/v1/commands" => restart_when(|| seen_it.is_set()),
            _ => Reply::new(204),
        }
    });
    store_token(&settings);
    std::fs::write(&settings.watchdog_state_path, "desired=x\nproven=x\n").unwrap();
    prepare(&settings);
    run::run(&settings).unwrap();
    assert!(arrived.is_set(), "fleet never got {wanted}");
    server.seen()
}

#[test]
fn a_run_reconciles_the_held_desired_state() {
    let digest = format!("sha256:{}", "a".repeat(64));
    let service = json!({"image": "x", "version": "1", "digest": digest});
    let held = json!({
        "desired_state": {"revision": 7,
            "services": {"thermoctl": service, "zigbee2mqtt": service,
                         "mosquitto": service, "agent": service},
            "window": {"from_": "10:00", "until": "16:00", "not_below_outdoor_temp_c": -5.0}},
        "pilot_mode": false,
    });
    let seen = run_until_fleet_gets("/v1/desired-state/result", |settings| {
        std::fs::write(
            settings.data_dir.join("desired_state_held"),
            held.to_string(),
        )
        .unwrap();
    });
    let report = seen
        .iter()
        .find(|seen| seen.target == "/v1/desired-state/result")
        .unwrap();
    let report: Value = serde_json::from_slice(&report.body).unwrap();
    assert_eq!(report["revision"], 7, "{report}");
}

#[test]
fn a_run_sends_heartbeats_without_being_asked() {
    run_until_fleet_gets("/v1/heartbeat", |_| {});
}

#[test]
fn a_run_takes_the_daily_backup_without_being_asked() {
    run_until_fleet_gets("/v1/backups?kind=device_config", |_| {});
}

#[test]
fn a_run_writes_the_health_report_for_the_watchdog() {
    let digest = format!("sha256:{}", "d".repeat(64));
    let held = format!("{}@{digest}", sources::allowed_source("agent").unwrap());
    let docker = FakeDocker::start(move |seen| match seen.target.as_str() {
        "/containers/thermoctl-agent/json" => Reply::json(200, r#"{"Image":"own"}"#),
        "/images/own/json" => Reply::json(200, &json!({"RepoDigests": [held]}).to_string()),
        _ => Reply::new(404),
    });
    let directory = TempDir::new();
    let report = directory.path().join("health.env");
    let written = report.clone();
    let (_server, mut settings) = fleet(&directory, move |seen| match seen.target.as_str() {
        "/v1/commands" => restart_when(|| written.exists()),
        _ => Reply::new(204),
    });
    settings.docker_socket = docker.socket();
    store_token(&settings);
    std::fs::write(&settings.watchdog_state_path, "desired=x\nproven=x\n").unwrap();
    run::run(&settings).unwrap();
    let report = std::fs::read_to_string(report).expect("no health report");
    assert!(report.contains(&format!("\ndigest={digest}\n")), "{report}");
}

#[test]
fn a_restart_command_ends_the_run_after_its_result() {
    let directory = TempDir::new();
    let (server, settings) = fleet(&directory, |seen| match seen.target.as_str() {
        "/v1/commands" => sse(concat!(
            "event: command\nid: 1\n",
            r#"data: {"id":"r1","command":"agent_restart","expires_at":"2099-01-01T00:00:00Z","protocol_version":1}"#,
            "\n\n"
        )),
        "/v1/commands/r1/result" => Reply::new(204),
        _ => Reply::new(503),
    });
    store_token(&settings);
    std::fs::write(&settings.watchdog_state_path, "desired=x\nproven=x\n").unwrap();
    run::run(&settings).unwrap();
    let result = server
        .seen()
        .into_iter()
        .find(|seen| seen.target == "/v1/commands/r1/result")
        .unwrap();
    assert!(String::from_utf8_lossy(&result.body).contains("\"successful\":true"));
    assert_eq!(
        result.header("authorization"),
        Some(&*format!("Bearer {TOKEN}"))
    );
    // No bookmark: fleet must not count the command as seen by a new process.
    assert!(!settings.data_dir.join("commands_last_event_id").exists());
    assert_eq!(
        std::fs::read_to_string(&settings.led_status_path).unwrap(),
        "timestamp=0\ncloud_contact=ok\nfault=unknown\ncontrol=unknown\n"
    );
}

#[test]
fn without_the_flag_backups_are_named_after_the_token() {
    let directory = TempDir::new();
    let commands = Arc::new(AtomicUsize::new(0));
    let (server, mut settings) = fleet(&directory, move |seen| match seen.target.as_str() {
        "/v1/commands" if commands.fetch_add(1, Ordering::SeqCst) == 0 => sse(concat!(
            "event: command\nid: 1\n",
            r#"data: {"id":"b1","command":"backup_now","expires_at":"2099-01-01T00:00:00Z","protocol_version":1}"#,
            "\n\n",
            "event: command\nid: 2\n",
            r#"data: {"id":"r1","command":"agent_restart","expires_at":"2099-01-01T00:00:00Z","protocol_version":1}"#,
            "\n\n"
        )),
        target if target.ends_with("/result") => Reply::new(204),
        _ => Reply::new(503),
    });
    settings.apartment_id = None;
    store_token(&settings);
    std::fs::write(&settings.watchdog_state_path, "desired=x\nproven=x\n").unwrap();
    run::run(&settings).unwrap();
    let result = server
        .seen()
        .into_iter()
        .find(|seen| seen.target == "/v1/commands/b1/result")
        .unwrap();
    // Configured: the answer is about the missing recipients, not about a
    // gateway that cannot back up at all.
    let body = String::from_utf8_lossy(&result.body).into_owned();
    assert!(body.contains("Gerätekonfiguration:"), "{body}");
}

#[test]
fn a_refused_token_ends_the_run_with_the_led_showing_it() {
    let directory = TempDir::new();
    let (_server, settings) = fleet(&directory, |_| Reply::new(401));
    store_token(&settings);
    let error = run::run(&settings).unwrap_err();
    assert!(matches!(error, RunError::Auth), "{error:?}");
    assert!(
        std::fs::read_to_string(&settings.led_status_path)
            .unwrap()
            .contains("cloud_contact=lost")
    );
}

#[test]
fn a_rotation_is_tried_once_and_its_failure_is_remembered() {
    let directory = TempDir::new();
    let challenges = Arc::new(AtomicUsize::new(0));
    let count = challenges.clone();
    let (_server, settings) = fleet(&directory, move |seen| {
        if seen.target.ends_with("/token-rotation/challenge") {
            count.fetch_add(1, Ordering::SeqCst);
            return Reply::new(409);
        }
        Reply::new(401).header("WWW-Authenticate", "Bearer error=\"reauth_required\"")
    });
    store_token(&settings);
    let error = run::run(&settings).unwrap_err();
    assert!(matches!(error, RunError::Rotation(_)), "{error:?}");
    assert!(
        error
            .to_string()
            .starts_with("token re-authentication failed: ")
    );
    assert_eq!(challenges.load(Ordering::SeqCst), 1);
    assert!(settings.data_dir.join("reauth_backoff").exists());
}

#[test]
fn a_new_token_for_another_apartment_is_not_stored() {
    let directory = TempDir::new();
    let (_server, settings) = fleet(&directory, |seen| {
        if seen.target.ends_with("/token-rotation/challenge") {
            return Reply::json(200, r#"{"nonce":"n","expires_at":"2099-01-01T00:00:00Z"}"#);
        }
        if seen.target.ends_with("/token-rotation/token") {
            let token = TOKEN.replace("flat-1", "flat-2");
            return Reply::json(200, &json!({ "token": token }).to_string());
        }
        Reply::new(401).header("WWW-Authenticate", "Bearer error=\"reauth_required\"")
    });
    store_token(&settings);
    assert!(run::run(&settings).is_err());
    let stored = std::fs::read_to_string(settings.data_dir.join("agent_token")).unwrap();
    assert_eq!(stored, TOKEN);
}

#[test]
fn an_unregistered_or_tampered_data_directory_does_not_run() {
    let directory = TempDir::new();
    let (server, settings) = fleet(&directory, |_| Reply::new(204));
    assert!(matches!(run::run(&settings), Err(RunError::NotRegistered)));
    let token = settings.data_dir.join("agent_token");
    std::os::unix::fs::symlink(directory.path().join("elsewhere"), &token).unwrap();
    assert!(matches!(run::run(&settings), Err(RunError::UnsafeState)));
    std::fs::remove_file(&token).unwrap();
    store_token(&settings);
    std::os::unix::fs::symlink("elsewhere", settings.data_dir.join("executed_command_ids"))
        .unwrap();
    assert!(matches!(run::run(&settings), Err(RunError::UnsafeState)));
    assert!(
        server
            .seen()
            .iter()
            .all(|seen| seen.target != "/v1/commands")
    );
}

#[test]
fn an_unusable_rotation_answer_also_starts_a_backoff() {
    let directory = TempDir::new();
    let (_server, settings) = fleet(&directory, |seen| {
        if seen.target.ends_with("/token-rotation/challenge") {
            return Reply::json(200, "not the challenge model");
        }
        Reply::new(401).header("WWW-Authenticate", "Bearer error=\"reauth_required\"")
    });
    store_token(&settings);
    let error = run::run(&settings).unwrap_err();
    assert!(matches!(error, RunError::Failed(_)), "{error:?}");
    assert!(settings.data_dir.join("reauth_backoff").exists());
}

#[test]
fn a_maintenance_request_is_answered_and_refused_without_a_local_key() {
    let directory = TempDir::new();
    let (server, mut settings) = fleet(&directory, |seen| match seen.target.as_str() {
        "/v1/commands" => sse(concat!(
            "event: maintenance\n",
            r#"data: {"request_id":"0123456789abcdef0123456789abcdef","expires_at":"2099-01-01T00:00:00Z","tool":null,"grant":null,"lines":null,"revoke_grant_id":"fedcba9876543210fedcba9876543210","command":null,"output":null}"#,
            "\n\n",
            "event: command\nid: 1\n",
            r#"data: {"id":"r1","command":"agent_restart","expires_at":"2099-01-01T00:00:00Z","protocol_version":1}"#,
            "\n\n"
        )),
        "/v1/commands/r1/result" | "/v1/maintenance/results" => Reply::new(204),
        _ => Reply::new(503),
    });
    settings.maintenance_public_key_path = directory.path().join("no-key");
    store_token(&settings);
    std::fs::write(&settings.watchdog_state_path, "desired=x\nproven=x\n").unwrap();
    run::run(&settings).unwrap();
    let sent = server
        .seen()
        .into_iter()
        .find(|seen| seen.target == "/v1/maintenance/results")
        .unwrap();
    let body = String::from_utf8_lossy(&sent.body).into_owned();
    assert!(body.contains("\"rejection\":\"not_configured\""), "{body}");
}

#[test]
fn maintenance_tools_use_the_settings_of_this_run() {
    let key = SigningKey::from_bytes(&[11; 32]);
    let at = |minutes| {
        (Timestamp::now() + SignedDuration::from_mins(minutes))
            .strftime("%Y-%m-%dT%H:%M:%SZ")
            .to_string()
    };
    let (from, until, soon) = (at(-1), at(10), at(1));
    let events: String = [
        ("control_probe", "fix", json!({"output": 7})),
        ("connectivity_check", "check", json!({})),
    ]
    .into_iter()
    .map(|(tool, class, extra)| {
        let request = signed_request(&key, tool, class, [&from, &until], &soon, extra);
        format!(
            "event: maintenance\ndata: {}\n\n",
            serde_json::to_string(&request).unwrap()
        )
    })
    .collect();
    let channel = format!(
        "{events}event: command\nid: 1\ndata: {}\n\n",
        r#"{"id":"r1","command":"agent_restart","expires_at":"2099-01-01T00:00:00Z","protocol_version":1}"#
    );
    let directory = TempDir::new();
    let root = directory.path();
    let (server, mut settings) = fleet(&directory, move |seen| match seen.target.as_str() {
        "/v1/commands" => sse(&channel),
        "/v1/commands/r1/result" | "/v1/maintenance/results" => Reply::new(204),
        _ => Reply::new(503),
    });
    let (url, thermoctl) =
        plain_http(|_| r#"{"accepted":true,"rejection":null,"ends_at":"2099-01-01T00:00:00Z"}"#);
    std::fs::write(
        root.join("key"),
        encode_signature(&key.verifying_key().to_bytes()),
    )
    .unwrap();
    std::fs::write(root.join("probe-token"), "configured-token\n").unwrap();
    std::fs::write(settings.data_dir.join("thermoctl_token"), "default-token\n").unwrap();
    settings.maintenance_public_key_path = root.join("key");
    settings.thermoctl_url = url;
    settings.thermoctl_token_file = Some(root.join("probe-token"));
    store_token(&settings);
    std::fs::write(&settings.watchdog_state_path, "desired=x\nproven=x\n").unwrap();
    run::run(&settings).unwrap();

    let results: Vec<Value> = server
        .seen()
        .iter()
        .filter(|seen| seen.target == "/v1/maintenance/results")
        .map(|seen| serde_json::from_slice(&seen.body).unwrap())
        .collect();
    assert_eq!(results.len(), 2);
    assert_eq!(results[0]["output"]["accepted"], true, "{}", results[0]);
    // The heartbeat talks to the same thermoctl.
    let probe = thermoctl
        .try_iter()
        .find(|sent| sent.starts_with("POST /api/v1/control-probe "))
        .expect("the probe did not reach the configured address");
    assert!(
        probe
            .to_lowercase()
            .contains("authorization: bearer configured-token\r\n"),
        "{probe}"
    );
    // The test authority is trusted through the settings only.
    let checks = results[1]["output"]["checks"].as_array().unwrap();
    assert!(
        checks.len() == 3 && checks.iter().all(|check| check["ok"] == true),
        "{}",
        results[1]
    );
    assert!(settings.data_dir.join("maintenance_state.json").is_file());
}

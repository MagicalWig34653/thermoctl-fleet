//! Ported from `tests/test_agent_heartbeat_sender.py`, `..._thermoctl_reader.py`,
//! `..._storage_wear.py`, `..._zigbee_report.py` and `..._collect_heartbeat.py`.

mod common;

use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicU16, Ordering};

use common::TempDir;
use common::tls::{Authority, Reply, Server};
use fleet_agent::heartbeat::{self, HeartbeatError, HeartbeatReporter, ReporterSettings};
use fleet_agent::http::{Client, Trust};
use fleet_agent::{storage_wear, thermoctl_reader, zigbee_report};
use fleet_protocol::Heartbeat;
use serde_json::{Value, json};

const APARTMENT: &str = "house7-a03";

fn beat(sent_at: &str, apartment: &str) -> Heartbeat {
    serde_json::from_value(json!({
        "apartment": apartment,
        "sent_at": sent_at,
        "agent": "0.1.0",
        "protocol_version": 1,
        "thermoctl": {"version": "0.9.5", "reachable": true, "mode": "armed"},
        "control": null,
        "devices": null,
        "system": {"uptime_s": 10, "memory_free_percent": 50, "disk_free_percent": 50,
                   "clock_drift_s": 0.1},
        "open_faults": [],
    }))
    .unwrap()
}

fn buffer(path: &Path) -> Vec<Value> {
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn unreachable_client() -> Client {
    Client::new("https://127.0.0.1:1", Trust::System).unwrap()
}

/// A fleet whose batch and single endpoints answer with the given statuses.
fn fleet(batch: u16, single: u16) -> (Server, Client, Arc<AtomicU16>) {
    let authority = Authority::new();
    let status = Arc::new(AtomicU16::new(single));
    let current = status.clone();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), move |seen| {
        Reply::new(match seen.target.as_str() {
            "/v1/heartbeats" => batch,
            "/v1/heartbeat" => current.load(Ordering::Relaxed),
            _ => 404,
        })
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    (server, client, status)
}

fn targets(server: &Server) -> Vec<String> {
    server.seen().into_iter().map(|seen| seen.target).collect()
}

fn send(client: &Client, beat: &Heartbeat, path: &Path) -> Result<bool, HeartbeatError> {
    heartbeat::send_heartbeat(client, beat, APARTMENT, path)
}

#[test]
fn an_unreachable_fleet_buffers_the_newest_240_privately() {
    use std::os::unix::fs::PermissionsExt;
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    let client = unreachable_client();
    for index in 0..245 {
        let sent_at = format!("2026-09-22T00:{:02}:{:02}Z", index / 60, index % 60);
        assert!(!send(&client, &beat(&sent_at, APARTMENT), &path).unwrap());
    }
    let stored = buffer(&path);
    assert_eq!(stored.len(), 240);
    assert_eq!(stored[0]["sent_at"], "2026-09-22T00:00:05Z");
    let mode = std::fs::metadata(&path).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
}

#[test]
fn the_buffer_goes_first_in_one_batch() {
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    for hour in 10..13 {
        let sent_at = format!("2026-09-22T{hour}:00:00Z");
        send(&unreachable_client(), &beat(&sent_at, APARTMENT), &path).unwrap();
    }
    let (server, client, _) = fleet(204, 204);
    client.set_bearer(Some("tok"));
    assert!(send(&client, &beat("2026-09-22T14:00:00Z", APARTMENT), &path).unwrap());
    assert_eq!(targets(&server), ["/v1/heartbeats", "/v1/heartbeat"]);
    let batch: Vec<Value> = serde_json::from_slice(&server.seen()[0].body).unwrap();
    assert_eq!(batch.len(), 3);
    assert_eq!(server.seen()[0].header("authorization"), Some("Bearer tok"));
    assert!(buffer(&path).is_empty());
}

#[test]
fn a_refused_token_is_reported_and_nothing_is_buffered() {
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    for status in [401, 403] {
        let (_server, client, _) = fleet(204, status);
        let result = send(&client, &beat("2026-09-22T14:00:00Z", APARTMENT), &path);
        assert!(matches!(result, Err(HeartbeatError::Auth(_))), "{result:?}");
        assert!(!path.exists());
    }
}

#[test]
fn a_refused_batch_keeps_the_buffer_unchanged() {
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    let old = beat("2026-09-22T10:00:00Z", APARTMENT);
    send(&unreachable_client(), &old, &path).unwrap();
    let before = std::fs::read(&path).unwrap();

    let (server, client, _) = fleet(403, 204);
    let result = send(&client, &beat("2026-09-22T11:00:00Z", APARTMENT), &path);
    assert!(matches!(result, Err(HeartbeatError::Auth(_))));
    assert_eq!(targets(&server), ["/v1/heartbeats"]);
    assert_eq!(std::fs::read(&path).unwrap(), before);

    // Any other failure keeps it too, and the new heartbeat is still tried.
    let (server, client, _) = fleet(500, 204);
    assert!(send(&client, &beat("2026-09-22T11:00:00Z", APARTMENT), &path).unwrap());
    assert_eq!(targets(&server), ["/v1/heartbeats", "/v1/heartbeat"]);
    assert_eq!(std::fs::read(&path).unwrap(), before);
}

#[test]
fn a_server_error_buffers_the_heartbeat() {
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    let (_server, client, _) = fleet(204, 500);
    assert!(!send(&client, &beat("2026-09-22T10:00:00Z", APARTMENT), &path).unwrap());
    assert_eq!(buffer(&path).len(), 1);
}

#[test]
fn another_apartment_is_never_sent() {
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    let (server, client, _) = fleet(204, 204);
    let other = beat("2026-09-22T10:00:00Z", "house1-a01");
    let result = send(&client, &other, &path);
    assert!(matches!(result, Err(HeartbeatError::ApartmentMismatch(_))));
    assert!(targets(&server).is_empty() && !path.exists());

    // Left over from an earlier registration: dropped, not sent.
    std::fs::write(&path, serde_json::to_string(&[other]).unwrap()).unwrap();
    assert!(send(&client, &beat("2026-09-22T11:00:00Z", APARTMENT), &path).unwrap());
    assert_eq!(targets(&server), ["/v1/heartbeat"]);
    assert!(buffer(&path).is_empty());
}

#[test]
fn an_empty_or_damaged_buffer_does_not_stop_heartbeats() {
    let directory = TempDir::new();
    let path = directory.path().join("buffer.json");
    let (server, client, _) = fleet(204, 204);
    for content in ["   \n", "{not json", "[{}]", "{}"] {
        std::fs::write(&path, content).unwrap();
        assert!(send(&client, &beat("2026-09-22T11:00:00Z", APARTMENT), &path).unwrap());
    }
    assert_eq!(targets(&server), ["/v1/heartbeat"; 4]);
}

/// thermoctl on the loopback, plain HTTP, one answer per connection.
fn thermoctl(body: &'static str) -> (String, Arc<std::sync::Mutex<Vec<String>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
    let record = seen.clone();
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut line = String::new();
            while reader.read_line(&mut line).unwrap() > 0 && !line.ends_with("\r\n\r\n") {}
            record.lock().unwrap().push(line);
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
        }
    });
    (url, seen)
}

const HEALTH: &str = r#"{"version":"0.30.0","mode":"armed","control":{"last_decision":null,
"zones":1,"zones_with_heat_demand":0,"zones_without_reading":0},"devices":{"zigbee_bridge":
"online","silent_devices":0},"open_faults":[]}"#;

#[test]
fn thermoctl_is_asked_with_its_token_only_when_there_is_one() {
    let directory = TempDir::new();
    let token = directory.path().join("thermoctl-token");
    let (url, seen) = thermoctl(HEALTH);
    for content in [None, Some(""), Some("two words\n"), Some("gr\u{fc}n\n")] {
        if let Some(content) = content {
            std::fs::write(&token, content).unwrap();
        }
        let snapshot = thermoctl_reader::read_thermoctl(&url, &token);
        assert!(!snapshot.thermoctl.reachable, "{content:?}");
    }
    assert!(seen.lock().unwrap().is_empty());

    std::fs::write(&token, "secret-token\n").unwrap();
    let snapshot = thermoctl_reader::read_thermoctl(&url, &token);
    assert_eq!(snapshot.thermoctl.version.as_deref(), Some("0.30.0"));
    let request = seen.lock().unwrap()[0].to_lowercase();
    assert!(
        request.starts_with("get /api/v1/health http/1.1\r\n"),
        "{request}"
    );
    assert!(request.contains("authorization: bearer secret-token\r\n"));
}

fn write(root: &Path, name: &str, content: &str) {
    let path = root.join(name);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(path, content).unwrap();
}

#[test]
fn the_fill_level_and_the_staging_size_are_reported() {
    let directory = TempDir::new();
    let data = directory.path().join("data");
    write(&data, "staging/a", "12345");
    write(&data, "staging/deep/er/.hidden", "123");
    write(directory.path(), "elsewhere/big", "1234567890");
    let staging = data.join("staging");
    std::os::unix::fs::symlink(directory.path().join("elsewhere"), staging.join("dir-link"))
        .unwrap();
    std::os::unix::fs::symlink(
        directory.path().join("elsewhere/big"),
        staging.join("file-link"),
    )
    .unwrap();

    let report = storage_wear::read_storage_report(
        &directory.path().join("sys"),
        None,
        Some(&data),
        Some(&staging),
    );
    // A linked directory is not entered; a linked file counts, as in Python.
    assert_eq!(report.staging_used_bytes, Some(18));
    assert!(
        report
            .data_free_percent
            .is_some_and(|percent| percent <= 100)
    );

    let gone = directory.path().join("gone");
    let report = storage_wear::read_storage_report(&gone, None, Some(&gone), Some(&gone));
    assert_eq!(
        (report.data_free_percent, report.staging_used_bytes),
        (None, None)
    );
}

fn reporter(directory: &Path, client: Client) -> HeartbeatReporter {
    HeartbeatReporter::new(ReporterSettings {
        client,
        apartment: APARTMENT.into(),
        agent_version: "9.9.9".into(),
        thermoctl_url: "http://127.0.0.1:1".into(),
        thermoctl_token_file: directory.join("thermoctl-token"),
        buffer_path: directory.join("heartbeat-buffer.json"),
        sys_root: directory.join("sys"),
        proc_root: directory.join("proc"),
        data_path: directory.to_path_buf(),
        fleet_path: Box::new(|| None),
    })
}

#[test]
fn the_reporter_collects_all_parts_and_measures_the_clock() {
    let directory = TempDir::new();
    write(directory.path(), "proc/uptime", "42.9 1.0\n");
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), |seen| {
        match seen.target.as_str() {
            "/healthz" => Reply::new(200).header("Date", "Sat, 01 Jan 2000 00:00:00 GMT"),
            _ => Reply::new(204),
        }
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    assert!(reporter(directory.path(), client).report().unwrap());

    let sent: Heartbeat = serde_json::from_slice(&server.seen()[1].body).unwrap();
    assert_eq!(sent.apartment, APARTMENT);
    assert_eq!(sent.agent, "9.9.9");
    assert_eq!(sent.protocol_version, fleet_protocol::PROTOCOL_VERSION);
    assert!(!sent.thermoctl.reachable);
    assert_eq!(sent.system.uptime_s, Some(42));
    assert!(sent.system.clock_drift_s.unwrap() > 800_000_000.0);
    assert!(sent.storage.is_some());
    assert!(sent.sent_at.is_aware());
}

#[test]
fn the_reporter_buffers_while_fleet_is_down() {
    let directory = TempDir::new();
    assert!(
        !reporter(directory.path(), unreachable_client())
            .report()
            .unwrap()
    );
    let stored = buffer(&directory.path().join("heartbeat-buffer.json"));
    assert_eq!(stored[0]["system"]["clock_drift_s"], Value::Null);
    assert_eq!(stored[0]["storage"]["medium"], "other");
}

const SNAPSHOT: &str = r#"{"taken_at":"2026-12-23T10:00:00+01:00","nodes":[{"role":"coordinator",
"depth":0,"lqi":null}],"links":[]}"#;

#[test]
fn only_a_sound_snapshot_file_is_read() {
    let directory = TempDir::new();
    let path = directory.path().join("topology.json");
    assert!(zigbee_report::read_snapshot(&path).is_none());
    std::fs::write(&path, SNAPSHOT).unwrap();
    assert!(zigbee_report::read_snapshot(&path).is_some());
    let padded = format!("{SNAPSHOT}{}", " ".repeat(256 * 1024));
    let naive = SNAPSHOT.replace("+01:00", "");
    for content in ["{", "[]", &naive, &padded] {
        std::fs::write(&path, content).unwrap();
        assert!(zigbee_report::read_snapshot(&path).is_none());
    }
    std::fs::write(directory.path().join("real"), SNAPSHOT).unwrap();
    std::fs::remove_file(&path).unwrap();
    std::os::unix::fs::symlink(directory.path().join("real"), &path).unwrap();
    assert!(zigbee_report::read_snapshot(&path).is_none());
    std::fs::remove_file(&path).unwrap();
    rustix::fs::mkfifoat(rustix::fs::CWD, &path, rustix::fs::Mode::RWXU).unwrap();
    assert!(zigbee_report::read_snapshot(&path).is_none());
}

#[test]
fn each_snapshot_is_sent_once_and_a_refused_one_again() {
    let directory = TempDir::new();
    let path = directory.path().join("topology.json");
    let authority = Authority::new();
    let status = Arc::new(AtomicU16::new(500));
    let current = status.clone();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), move |_| {
        Reply::new(current.load(Ordering::Relaxed))
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    let mut last = None;

    zigbee_report::report_once(&client, &path, &mut last);
    assert!(server.seen().is_empty());
    std::fs::write(&path, SNAPSHOT).unwrap();
    zigbee_report::report_once(&client, &path, &mut last);
    status.store(204, Ordering::Relaxed);
    zigbee_report::report_once(&client, &path, &mut last);
    zigbee_report::report_once(&client, &path, &mut last);

    let seen = server.seen();
    assert_eq!(seen.len(), 2);
    assert_eq!(seen[1].target, "/v1/zigbee-topology");
    assert_eq!(seen[1].header("content-type"), Some("application/json"));
    let body: Value = serde_json::from_slice(&seen[1].body).unwrap();
    assert_eq!(body["taken_at"], "2026-12-23T10:00:00+01:00");
}

//! Ported from `tests/test_agent_loop*.py`, `..._state_files_symlink.py`,
//! `..._health_report.py` and `..._docker_socket.py`.

mod common;

use std::path::Path;

use common::TempDir;
use common::docker::{FakeDocker, frames};
use common::tls::Reply;
use fleet_agent::docker::Docker;
use fleet_agent::state;
use jiff::Timestamp;

const DIGEST_A: &str = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const DIGEST_B: &str = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

fn read(path: &Path) -> String {
    std::fs::read_to_string(path).unwrap()
}

#[test]
fn the_executed_ids_keep_the_last_200_and_fail_closed() {
    let directory = TempDir::new();
    let path = directory.path().join("deep/executed_command_ids");
    let mut ids = state::load_executed_ids(&path).unwrap();
    assert!(ids.is_empty());
    for index in 0..205 {
        state::record_executed(&mut ids, &format!("c{index}"), &path).unwrap();
    }
    let loaded = state::load_executed_ids(&path).unwrap();
    assert_eq!(loaded, ids);
    assert_eq!((loaded.len(), loaded[0].as_str()), (200, "c5"));
    assert!(read(&path).ends_with("c204\n"));

    std::fs::remove_file(&path).unwrap();
    std::os::unix::fs::symlink("/dev/null", &path).unwrap();
    assert!(state::load_executed_ids(&path).is_err());
    assert!(state::record_executed(&mut ids, "x", &path).is_err());
}

#[test]
fn the_local_log_cannot_be_forged_and_stays_bounded() {
    let directory = TempDir::new();
    let path = directory.path().join("agent.log");
    state::append_local_log(&path, "a\nb\r\\c", 200);
    let line = read(&path);
    let (stamp, rest) = line.split_once(' ').unwrap();
    assert!(stamp.ends_with("+00:00"), "{stamp}");
    assert_eq!(rest, "a\\nb\\r\\\\c\n");

    state::append_local_log(&path, &"ü".repeat(500), 200);
    assert!(read(&path).len() <= 200 + line.len());
    state::append_local_log(&path, "after", 200);
    assert!(read(&directory.path().join("agent.log.1")).contains('ü'));
    assert!(read(&path).ends_with(" after\n"));

    let target = directory.path().join("target");
    std::fs::write(&target, "").unwrap();
    std::fs::remove_file(&path).unwrap();
    std::os::unix::fs::symlink(&target, &path).unwrap();
    state::append_local_log(&path, "secret", 1000);
    assert_eq!(read(&target), "");
}

#[test]
fn the_watchdog_and_led_files_have_the_shape_the_watchdog_reads() {
    use std::os::unix::fs::PermissionsExt;
    let directory = TempDir::new();
    let path = directory.path().join("state.env");
    let mode = |path: &Path| std::fs::metadata(path).unwrap().permissions().mode() & 0o777;
    assert_eq!(state::read_watchdog_state(&path), None);

    state::report_watchdog_state(&path, DIGEST_B, Some(DIGEST_A)).unwrap();
    let written = read(&path);
    let (head, since) = written.split_once("since=").unwrap();
    assert_eq!(head, format!("desired={DIGEST_B}\nproven={DIGEST_A}\n"));
    assert!(since.trim_end().parse::<i64>().unwrap() > 1_700_000_000);
    assert_eq!(mode(&path), 0o644);

    for incomplete in ["desired=x\n", "desired=x\nproven=\n", ""] {
        std::fs::write(&path, incomplete).unwrap();
        assert_eq!(state::read_watchdog_state(&path), None);
    }

    let health = directory.path().join("health.env");
    state::report_health(&health, DIGEST_A, "0.1.0-dev").unwrap();
    let written = read(&health);
    assert!(written.starts_with("timestamp="));
    assert!(written.ends_with(&format!("digest={DIGEST_A}\nversion=0.1.0-dev\n")));
    assert_eq!(mode(&health), 0o644);

    let led = directory.path().join("run/led-status.env");
    state::report_led_status(&led, true).unwrap();
    assert_eq!(
        read(&led),
        "timestamp=0\ncloud_contact=ok\nfault=unknown\ncontrol=unknown\n"
    );
    state::report_led_status(&led, false).unwrap();
    assert!(read(&led).contains("cloud_contact=lost\n"));
    assert_eq!(mode(&led), 0o644);
}

#[test]
fn proven_advances_only_after_an_hour_of_running_the_desired_digest() {
    let directory = TempDir::new();
    let path = directory.path().join("state.env");
    let now = Timestamp::from_second(1_000_000).unwrap();
    let cases = [
        (996_400, Some(DIGEST_B), true),
        (996_401, Some(DIGEST_B), false),
        (996_400, Some(DIGEST_A), false),
        (996_400, None, false),
        (0, Some(DIGEST_B), false),
    ];
    for (since, running, advances) in cases {
        let content = format!("desired={DIGEST_B}\nproven={DIGEST_A}\nsince={since}\n");
        std::fs::write(&path, &content).unwrap();
        let advanced = state::maybe_advance_proven(&path, now, running).unwrap();
        assert_eq!(advanced, advances, "{since} {running:?}");
        assert_eq!(read(&path) == content, !advances);
    }
}

#[test]
fn damaged_records_are_judged_as_python_judges_them() {
    let directory = TempDir::new();
    let path = directory.path().join("record");
    let good = format!(
        r#"{{"service":"thermoctl","previous_digest":"{DIGEST_A}","new_digest":"{DIGEST_B}","since":5}}"#
    );
    std::fs::write(&path, &good).unwrap();
    assert!(state::load_pending_swap(&path).unwrap().is_some());
    for broken in [
        "{",
        "[]",
        "{}",
        &good.replace("\"thermoctl\"", "\"agent\""),
        &good.replace("\"thermoctl\"", "\"other\""),
        &good.replace("\"since\":5", "\"since\":true"),
        &good.replace(DIGEST_A, "sha256:zz"),
    ] {
        std::fs::write(&path, broken).unwrap();
        assert!(state::load_pending_swap(&path).is_err(), "{broken}");
        assert_eq!(state::load_failed_rollback(&path), None);
        assert_eq!(state::load_held_desired_state(&path), None);
    }
    std::fs::remove_file(&path).unwrap();
    assert!(state::load_pending_swap(&path).unwrap().is_none());
}

#[test]
fn the_log_reads_ask_the_engine_as_the_python_agent_does() {
    let docker = FakeDocker::start(|seen| match seen.target.split('?').next().unwrap() {
        "/containers/thermoctl/logs" => Reply {
            status: 200,
            headers: Vec::new(),
            body: frames(&["one\ntwo\n", "three\n"]),
        },
        "/containers/thermoctl/json" => Reply::json(
            200,
            r#"{"Image":"sha256:img","RestartCount":2,"State":{"Status":"running",
               "StartedAt":"t","Running":true,"Health":{"Status":"starting"}}}"#,
        ),
        _ => Reply::new(404),
    });
    let engine = Docker::new(&docker.socket()).unwrap();
    assert_eq!(
        engine.log_lines("thermoctl", 7).unwrap(),
        ["one", "two", "three"]
    );
    let (lines, truncated) = engine.log_window("thermoctl", 1234, 2, 1000).unwrap();
    assert_eq!(
        (lines, truncated),
        (vec!["two".into(), "three".into()], true)
    );
    let (lines, truncated) = engine.log_window("thermoctl", 1234, 9, 16).unwrap();
    assert_eq!((lines, truncated), (vec!["one".into(), "two".into()], true));
    let found = engine.container_state("thermoctl").unwrap();
    assert_eq!(
        found,
        serde_json::json!({"status": "running", "started_at": "t", "restart_count": 2,
                           "health": "starting", "image": "sha256:img"})
    );
    assert_eq!(engine.healthy("thermoctl"), Some(false));
    assert_eq!(engine.healthy("gone"), None);
    assert!(engine.log_lines("gone", 1).is_err());
    let targets: Vec<String> = docker.seen().into_iter().map(|s| s.target).collect();
    assert_eq!(
        targets[..2],
        [
            "/containers/thermoctl/logs?stdout=1&stderr=1&tail=7",
            "/containers/thermoctl/logs?stdout=1&stderr=1&since=1234"
        ]
    );
}

#[test]
fn a_pull_is_by_digest_and_an_error_in_the_stream_counts() {
    let docker = FakeDocker::start(|seen| {
        if seen.target.contains("broken") {
            Reply::json(
                200,
                "{\"status\":\"x\"}\n{\"error\":\"manifest unknown\"}\n",
            )
        } else if seen.target.starts_with("/images/create") {
            Reply::json(200, "{\"status\":\"ok\"}\nnot json\n")
        } else if seen.target == format!("/images/ghcr.io/a/b@{DIGEST_A}/json") {
            Reply::json(
                200,
                &format!(r#"{{"RepoDigests":["ghcr.io/a/b@{DIGEST_A}"]}}"#),
            )
        } else {
            Reply::new(404)
        }
    });
    let engine = Docker::new(&docker.socket()).unwrap();
    engine.pull("ghcr.io/a/b", DIGEST_A).unwrap();
    assert!(engine.pull("broken", DIGEST_A).is_err());
    assert!(engine.verify_pulled("ghcr.io/a/b", DIGEST_A));
    assert!(!engine.verify_pulled("ghcr.io/a/b", DIGEST_B));
    assert_eq!(
        docker.seen()[0].target,
        format!(
            "/images/create?fromImage=ghcr.io%2Fa%2Fb&tag=sha256%3A{}",
            &DIGEST_A[7..]
        )
    );
}

#[test]
fn a_recreate_keeps_the_configuration_and_swaps_only_image_and_env() {
    let docker = FakeDocker::start(|seen| match (seen.method.as_str(), seen.target.as_str()) {
        ("GET", _) => Reply::json(
            200,
            r#"{"Config":{"Image":"old","Env":["A=1"],"Labels":{"k":"v"}},
               "HostConfig":{"NetworkMode":"host"}}"#,
        ),
        ("POST", "/containers/thermoctl/stop?t=30") => Reply::new(304),
        ("DELETE", "/containers/thermoctl-previous?force=true") => Reply::new(404),
        ("POST", "/containers/thermoctl/rename?name=thermoctl-previous") => Reply::new(204),
        ("POST", "/containers/create?name=thermoctl") => Reply::json(201, "{}"),
        ("POST", "/containers/thermoctl/start") => Reply::new(204),
        _ => Reply::new(500),
    });
    let engine = Docker::new(&docker.socket()).unwrap();
    engine.recreate("thermoctl", "new", None).unwrap();
    engine
        .recreate("thermoctl", "new", Some(&["B=2".to_owned()]))
        .unwrap();
    let created: Vec<serde_json::Value> = docker
        .seen()
        .into_iter()
        .filter(|seen| seen.target.starts_with("/containers/create"))
        .map(|seen| serde_json::from_slice(&seen.body).unwrap())
        .collect();
    assert_eq!(
        created[0],
        serde_json::json!({"Image": "new", "Env": ["A=1"], "Labels": {"k": "v"},
                           "HostConfig": {"NetworkMode": "host"}})
    );
    assert_eq!(created[1]["Env"], serde_json::json!(["B=2"]));

    let failing = FakeDocker::start(|seen| match seen.method.as_str() {
        "GET" => Reply::json(200, "{}"),
        _ => Reply::new(500),
    });
    let engine = Docker::new(&failing.socket()).unwrap();
    assert!(engine.recreate("thermoctl", "new", None).is_err());
    assert_eq!(failing.seen().len(), 2);
}

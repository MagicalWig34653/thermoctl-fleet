//! Maintenance access: replay of what the real Python executor decided, and the
//! parts that need a live peer (shell runner, control probe, connectivity).

mod common;

use std::io::{Read, Write};
use std::net::TcpListener;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use common::TempDir;
use common::docker::{FakeDocker, frames};
use common::maintenance::plain_http;
use common::tls::{Authority, Reply, Server};
use ed25519_dalek::SigningKey;
use fleet_agent::control_probe::ProbeClient;
use fleet_agent::http::Trust;
use fleet_agent::maintenance::{self, Executor, Sources};
use fleet_protocol::maintenance::MaintenanceRequest;
use jiff::Timestamp;
use serde_json::{Value, json};

fn sources_in(root: &Path) -> Sources {
    let mut sources = Sources::new(root.join("state"));
    sources.agent_version = Some("0.1.0-dev".into());
    sources.zigbee_snapshot_path = Some(root.join("zigbee.json"));
    sources.docker_socket = root.join("no-docker.sock");
    sources.shell_socket = root.join("shell.sock");
    sources.sys_class_net = root.join("net");
    sources.resolv_conf = root.join("resolv.conf");
    sources.proc_route = root.join("route");
    sources.proc_dir = root.join("proc");
    sources.thermal_path = root.join("thermal");
    sources.throttled_path = root.join("throttled");
    sources.rtc_path = root.join("rtc0");
    sources
}

/// Durations and the size of this machine's disk differ between runs.
fn comparable(mut result: Value) -> Value {
    if let Some(output) = result["output"].as_object_mut() {
        output.remove("disk_total_bytes");
        output.remove("disk_free_bytes");
        if let Some(checks) = output.get_mut("checks").and_then(Value::as_array_mut) {
            for check in checks {
                check.as_object_mut().unwrap().remove("duration_ms");
            }
        }
    }
    result
}

fn instants(state: &Value) -> Vec<(String, String, Timestamp)> {
    let mut found = Vec::new();
    for table in ["seen", "revoked"] {
        for (id, until) in state[table].as_object().into_iter().flatten() {
            let until = until.as_str().unwrap().parse().unwrap();
            found.push((table.to_owned(), id.clone(), until));
        }
    }
    found.sort();
    found
}

#[test]
fn every_decision_matches_the_python_executor() {
    let corpus: Vec<Value> =
        serde_json::from_str(include_str!("../fixtures/maintenance.json")).unwrap();
    let case = &corpus[0];
    let directory = TempDir::new();
    let root = directory.path();
    for (name, content) in case["files"].as_object().unwrap() {
        let path = root.join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, content.as_str().unwrap()).unwrap();
    }
    std::fs::create_dir(root.join("state")).unwrap();
    let logs: Vec<String> = case["logs"]
        .as_array()
        .unwrap()
        .iter()
        .map(|line| format!("{}\n", line.as_str().unwrap()))
        .collect();
    let inspect = case["inspect"].clone();
    let docker = FakeDocker::start(move |seen| {
        let path = seen.target.split('?').next().unwrap();
        let name = path.split('/').nth(2).unwrap_or_default();
        if path.ends_with("/logs") {
            let tail: usize = seen.target.rsplit_once("tail=").unwrap().1.parse().unwrap();
            let kept: Vec<&str> = logs
                .iter()
                .skip(logs.len().saturating_sub(tail))
                .map(String::as_str)
                .collect();
            return Reply {
                status: 200,
                headers: Vec::new(),
                body: frames(&kept),
            };
        }
        match inspect.get(name) {
            Some(found) => Reply::json(200, &found.to_string()),
            None => Reply::new(404),
        }
    });
    let public_key = root.join("key.txt");
    std::fs::write(&public_key, case["public_key"].as_str().unwrap()).unwrap();
    let log = root.join("state/agent.log");
    let executor = |with_key: bool| {
        let mut sources = sources_in(root);
        sources.docker_socket = docker.socket();
        let key = maintenance::load_public_key(&public_key).unwrap().unwrap();
        Executor::new(
            "flat-1".into(),
            with_key.then_some(key),
            root.join("state/maintenance_state.json"),
            log.clone(),
            sources,
        )
    };
    let mut current = executor(true);
    let mut written = String::new();
    let steps = case["steps"].as_array().unwrap();
    for (number, step) in steps.iter().enumerate() {
        let flag = |name: &str| {
            step["flags"]
                .as_array()
                .unwrap()
                .iter()
                .any(|flag| flag == name)
        };
        if flag("restart") {
            current = executor(true);
        }
        if flag("broken_log") {
            if log.is_file() {
                written += &std::fs::read_to_string(&log).unwrap();
                std::fs::remove_file(&log).unwrap();
            }
            std::fs::create_dir_all(&log).unwrap();
        } else if log.is_dir() {
            std::fs::remove_dir(&log).unwrap();
        }
        if flag("corrupt_state") {
            std::fs::write(root.join("state/maintenance_state.json"), "{\"seen\": []}").unwrap();
        }
        let request: MaintenanceRequest = serde_json::from_value(step["request"].clone()).unwrap();
        let at: Timestamp = step["at"].as_str().unwrap().parse().unwrap();
        let mut keyless;
        let user = if flag("no_key") {
            keyless = executor(false);
            &mut keyless
        } else {
            &mut current
        };
        user.now = Box::new(move || at);
        let result = serde_json::to_value(user.handle(&request)).unwrap();
        assert_eq!(
            comparable(result),
            comparable(step["result"].clone()),
            "step {number}: {}",
            step["request"]
        );
        let state: Value = serde_json::from_slice(
            &std::fs::read(root.join("state/maintenance_state.json")).unwrap(),
        )
        .unwrap();
        if !flag("corrupt_state") {
            assert_eq!(instants(&state), instants(&step["state"]), "step {number}");
        }
    }
    if log.is_file() {
        written += &std::fs::read_to_string(&log).unwrap();
    }
    let lines: Vec<&str> = written
        .lines()
        .map(|line| line.split_once(' ').unwrap().1)
        .collect();
    let expected: Vec<&str> = case["local_log"]
        .as_array()
        .unwrap()
        .iter()
        .map(|line| line.as_str().unwrap())
        .collect();
    assert_eq!(lines, expected);
}

#[test]
fn an_unusable_key_file_means_not_configured_and_a_link_is_refused() {
    let directory = TempDir::new();
    let path = directory.path().join("key");
    assert!(maintenance::load_public_key(&path).unwrap().is_none());
    for content in ["", "not base64 !!", "AAAA", &"A".repeat(43), "ümlaut"] {
        std::fs::write(&path, content).unwrap();
        assert!(
            maintenance::load_public_key(&path).unwrap().is_none(),
            "{content}"
        );
    }
    std::os::unix::fs::symlink(&path, directory.path().join("link")).unwrap();
    assert!(maintenance::load_public_key(&directory.path().join("link")).is_err());
}

/// A runner that reads the request and then lets `answer` write.
fn runner(
    socket: &Path,
    answer: impl FnOnce(UnixStream) + Send + 'static,
) -> thread::JoinHandle<String> {
    let listener = UnixListener::bind(socket).unwrap();
    thread::spawn(move || {
        let (mut connection, _) = listener.accept().unwrap();
        let mut request = String::new();
        connection.read_to_string(&mut request).unwrap();
        answer(connection);
        request
    })
}

#[test]
fn the_exit_code_counts_only_at_the_end_of_a_closed_stream() {
    let directory = TempDir::new();
    let run = |name: &str, answer: &'static [u8], stay_open: bool| {
        let socket = directory.path().join(name);
        let served = runner(&socket, move |mut connection| {
            connection.write_all(answer).unwrap();
            if stay_open {
                thread::sleep(Duration::from_secs(7));
            }
        });
        let output = maintenance::run_shell(&socket, "uname -a", 1).unwrap();
        assert_eq!(served.join().unwrap(), "1\nuname -a\n");
        output
    };
    let plain = run("a", b"Linux\n\0thermoctl-shell-exit=3\n", false);
    assert_eq!((plain.exit_code, plain.timed_out), (Some(3), false));
    assert_eq!(plain.output, "Linux\n");
    let faked = run("b", b"\0thermoctl-shell-exit=0\nmore\xff\0", false);
    assert_eq!((faked.exit_code, faked.timed_out), (None, true));
    assert_eq!(faked.output, "thermoctl-shell-exit=0\nmore\u{fffd}");
    let out_of_range = run("c", b"\0thermoctl-shell-exit=256\n", false);
    assert_eq!(out_of_range.exit_code, None);
    let open = run("d", b"\0thermoctl-shell-exit=0\n", true);
    assert_eq!((open.exit_code, open.timed_out), (None, true));
}

#[test]
fn a_flood_of_output_is_cut_off() {
    let directory = TempDir::new();
    let socket = directory.path().join("s");
    let served = runner(&socket, |mut connection| {
        // The reader hangs up once it has enough.
        while connection.write_all(&[b'x'; 4096]).is_ok() {}
    });
    let output = maintenance::run_shell(&socket, "yes", 2).unwrap();
    served.join().unwrap();
    assert!(output.truncated && output.exit_code.is_none());
    assert_eq!(output.output.len(), 32 * 1024);
}

fn signed_request(key: &SigningKey, tool: &str, class: &str, extra: Value) -> MaintenanceRequest {
    common::maintenance::signed_request(
        key,
        tool,
        class,
        ["2026-12-23T12:00:00Z", "2026-12-23T12:30:00Z"],
        "2026-12-23T12:12:00Z",
        extra,
    )
}

#[test]
fn a_probe_passes_only_number_person_and_grant_and_refuses_extra_fields() {
    let directory = TempDir::new();
    let root = directory.path();
    std::fs::create_dir(root.join("state")).unwrap();
    std::fs::write(root.join("token"), "thermoctl-token\n").unwrap();
    let (url, thermoctl) = plain_http(|request| {
        if request.starts_with("POST") {
            r#"{"accepted":true,"rejection":null,"ends_at":"2026-12-23T12:15:00Z"}"#
        } else {
            r#"{"outputs":[7],"active_output":null,"active_until":null,"last_switch":null,"temperature":21.5}"#
        }
    });
    let key = SigningKey::from_bytes(&std::array::from_fn(|i| i as u8));
    let mut sources = sources_in(root);
    sources.probe = Some(ProbeClient {
        base_url: url,
        token_file: root.join("token"),
    });
    let mut executor = Executor::new(
        "flat-1".into(),
        Some(key.verifying_key()),
        root.join("state/maintenance_state.json"),
        root.join("state/agent.log"),
        sources,
    );
    executor.now = Box::new(|| "2026-12-23T12:10:00Z".parse().unwrap());
    let request = signed_request(&key, "control_probe", "fix", json!({"output": 7}));
    let result = serde_json::to_value(executor.handle(&request)).unwrap();
    assert_eq!(result["output"]["accepted"], true, "{result}");
    let sent = thermoctl.recv().unwrap();
    let (head, body) = sent.split_once("\r\n\r\n").unwrap();
    assert!(
        head.starts_with("POST /api/v1/control-probe HTTP/1.1"),
        "{head}"
    );
    assert!(
        head.to_lowercase()
            .contains("authorization: bearer thermoctl-token")
    );
    let body: Value = serde_json::from_str(body).unwrap();
    assert_eq!(
        body,
        json!({"output": 7, "person": "technician", "grant_id": "a".repeat(32)})
    );
    // A reading in the answer is refused, not passed through.
    let status = signed_request(&key, "control_probe_status", "see", json!({}));
    let result = serde_json::to_value(executor.handle(&status)).unwrap();
    assert_eq!(result["rejection"], "tool_failed");
    assert!(!result.to_string().contains("21.5"));
}

#[test]
fn connectivity_uses_the_normal_certificate_checks() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), |_| Reply::new(204));
    let port: u16 = server.url().rsplit(':').next().unwrap().parse().unwrap();
    let directory = TempDir::new();
    let root = directory.path();
    std::fs::create_dir(root.join("state")).unwrap();
    let key = SigningKey::from_bytes(&[7; 32]);
    let check = |trust: Trust| {
        let mut sources = sources_in(root);
        sources.fleet_host = Some("127.0.0.1".into());
        sources.fleet_port = port;
        sources.trust = trust;
        let mut executor = Executor::new(
            "flat-1".into(),
            Some(key.verifying_key()),
            root.join("state/s.json"),
            root.join("state/agent.log"),
            sources,
        );
        executor.now = Box::new(|| "2026-12-23T12:10:00Z".parse().unwrap());
        let request = signed_request(&key, "connectivity_check", "check", json!({}));
        let result = serde_json::to_value(executor.handle(&request)).unwrap();
        std::fs::remove_file(root.join("state/s.json")).unwrap();
        result["output"]["checks"].clone()
    };
    let trusted = check(Trust::Only(authority.pem.clone()));
    assert!(
        trusted.as_array().unwrap().iter().all(|c| c["ok"] == true),
        "{trusted}"
    );
    let foreign = check(Trust::Only(Authority::new().pem));
    assert_eq!(foreign[2]["name"], "fleet_tls");
    assert_eq!(foreign[2]["error"], "tls");
}

/// An executor at 12:10, inside the window of `signed_request`'s grant.
fn at_ten_past(root: &Path, sources: Sources) -> (SigningKey, Executor) {
    std::fs::create_dir_all(root.join("state")).unwrap();
    let key = SigningKey::from_bytes(&[9; 32]);
    let mut executor = Executor::new(
        "flat-1".into(),
        Some(key.verifying_key()),
        root.join("state/maintenance_state.json"),
        root.join("state/agent.log"),
        sources,
    );
    executor.now = Box::new(|| "2026-12-23T12:10:00Z".parse().unwrap());
    (key, executor)
}

fn answer(executor: &mut Executor, request: &MaintenanceRequest) -> Value {
    serde_json::to_value(executor.handle(request)).unwrap()
}

#[test]
fn a_state_file_that_cannot_be_trusted_or_is_full_refuses_everything() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let state = root.join("state/maintenance_state.json");
    let entries = |count: usize, until: &str| -> Value {
        (0..count)
            .map(|n| (format!("{n:032x}"), json!(until)))
            .collect::<serde_json::Map<_, _>>()
            .into()
    };
    let later = "2026-12-23T13:00:00+00:00";
    let empty = r#"{"seen": {}, "revoked": {}}"#;
    let refused = [
        ("not json", "torn".to_owned()),
        ("empty", String::new()),
        ("half", r#"{"seen": {}}"#.to_owned()),
        ("too large", format!("{empty}{}", " ".repeat(300 * 1024))),
        (
            "seen full",
            json!({"seen": entries(1000, later), "revoked": {}}).to_string(),
        ),
        (
            "revoked full",
            json!({"seen": {}, "revoked": {"*": later}}).to_string(),
        ),
    ];
    let request = signed_request(&key, "self_test", "check", json!({}));
    for (name, content) in refused {
        std::fs::write(&state, &content).unwrap();
        let result = answer(&mut executor, &request);
        assert_eq!(result["rejection"], "not_configured", "{name}");
        // Nothing is rewritten: a revocation in there must not be lost.
        assert_eq!(std::fs::read_to_string(&state).unwrap(), content, "{name}");
    }
    // One below the limit, and entries that have expired, are no obstacle.
    for seen in [
        entries(999, later),
        entries(1000, "2026-12-23T12:00:00+00:00"),
    ] {
        std::fs::write(&state, json!({"seen": seen, "revoked": {}}).to_string()).unwrap();
        let request = signed_request(&key, "self_test", "check", json!({}));
        assert_eq!(answer(&mut executor, &request)["ok"], true);
    }
}

#[test]
fn a_command_gets_at_most_fifteen_seconds_and_its_output_is_not_logged() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let served = runner(&root.join("shell.sock"), |mut connection| {
        connection
            .write_all(b"SENSITIVE-OUTPUT\n\0thermoctl-shell-exit=0\n")
            .unwrap();
    });
    let request = signed_request(&key, "shell", "shell", json!({"command": "uname -a"}));
    let result = answer(&mut executor, &request);
    assert_eq!(result["output"]["output"], "SENSITIVE-OUTPUT\n", "{result}");
    // Twenty minutes are left on the grant.
    assert_eq!(served.join().unwrap(), "15\nuname -a\n");
    let log = std::fs::read_to_string(root.join("state/agent.log")).unwrap();
    assert!(log.contains("befehl=\"uname -a\"") && log.contains("rueckgabe=0"));
    assert!(!log.contains("SENSITIVE"), "{log}");
}

#[test]
fn nothing_reaches_the_runner_without_a_shell_grant() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let listener = UnixListener::bind(root.join("shell.sock")).unwrap();
    listener.set_nonblocking(true).unwrap();
    let shell = json!({"command": "uname -a"});
    let see_grant = signed_request(&key, "shell", "see", shell.clone());
    assert_eq!(
        answer(&mut executor, &see_grant)["rejection"],
        "class_not_granted"
    );
    // Signed by someone else, for the right class.
    let mut forged = signed_request(&SigningKey::from_bytes(&[1; 32]), "shell", "shell", shell);
    forged.request_id = "f".repeat(32);
    assert_eq!(answer(&mut executor, &forged)["rejection"], "bad_signature");
    assert!(listener.accept().is_err(), "the runner was contacted");
}

#[test]
fn a_token_file_with_more_than_one_word_sends_nothing() {
    let directory = TempDir::new();
    let root = directory.path();
    let (url, thermoctl) = plain_http(|_| "{}");
    let mut sources = sources_in(root);
    sources.probe = Some(ProbeClient {
        base_url: url,
        token_file: root.join("token"),
    });
    let (key, mut executor) = at_ten_past(root, sources);
    for (number, content) in ["two words\n", "one\ntwo", "", "  \n"].iter().enumerate() {
        std::fs::write(root.join("token"), content).unwrap();
        let mut request = signed_request(&key, "control_probe", "fix", json!({"output": 7}));
        request.request_id = format!("{number:032x}");
        assert_eq!(answer(&mut executor, &request)["rejection"], "tool_failed");
    }
    assert!(thermoctl.try_recv().is_err(), "thermoctl was contacted");
}

#[test]
fn the_state_file_is_readable_by_its_owner_only() {
    use std::os::unix::fs::PermissionsExt;
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let request = signed_request(&key, "self_test", "check", json!({}));
    assert_eq!(answer(&mut executor, &request)["ok"], true);
    let state = std::fs::metadata(root.join("state/maintenance_state.json")).unwrap();
    assert_eq!(state.permissions().mode() & 0o777, 0o600);
}

#[test]
fn a_stop_code_is_a_timeout_only_once_the_time_is_up() {
    let directory = TempDir::new();
    let run = |name: &str, code: u8, delay: Duration| {
        let socket = directory.path().join(name);
        let served = runner(&socket, move |mut connection| {
            thread::sleep(delay);
            writeln!(connection, "\0thermoctl-shell-exit={code}").unwrap();
        });
        let output = maintenance::run_shell(&socket, "exit", 1).unwrap();
        served.join().unwrap();
        assert_eq!(output.exit_code, Some(code));
        output.timed_out
    };
    for code in [124, 137] {
        // The command's own exit status.
        assert!(!run(&format!("early-{code}"), code, Duration::ZERO));
        assert!(run(
            &format!("late-{code}"),
            code,
            Duration::from_millis(1100)
        ));
    }
}

#[test]
fn the_last_fifty_answers_are_kept_and_no_more() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let requests: Vec<_> = (0..51)
        .map(|number| {
            let mut request = signed_request(&key, "self_test", "check", json!({}));
            request.request_id = format!("{number:032x}");
            request
        })
        .collect();
    for request in &requests {
        assert_eq!(answer(&mut executor, request)["ok"], true);
    }
    assert_eq!(answer(&mut executor, &requests[1])["ok"], true);
    assert_eq!(
        answer(&mut executor, &requests[0])["rejection"],
        "duplicate"
    );
}

/// Fails, instead of hanging, if `call` has not returned after seven seconds.
fn within_seven_seconds<T: Send + 'static>(call: impl FnOnce() -> T + Send + 'static) -> T {
    let (sender, receiver) = mpsc::channel();
    let start = Instant::now();
    thread::spawn(move || sender.send(call()));
    let result = receiver
        .recv_timeout(Duration::from_secs(7))
        .expect("no time limit");
    assert!(start.elapsed() >= Duration::from_secs(4), "gave up early");
    result
}

#[test]
fn a_probe_of_a_silent_thermoctl_is_given_up() {
    let directory = TempDir::new();
    std::fs::write(directory.path().join("token"), "token").unwrap();
    // Connections are accepted by the kernel; nothing ever answers.
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let probe = ProbeClient {
        base_url: format!("http://{}", listener.local_addr().unwrap()),
        token_file: directory.path().join("token"),
    };
    assert!(within_seven_seconds(move || probe.status().is_err()));
}

#[test]
fn a_tls_handshake_without_an_answer_is_given_up() {
    let directory = TempDir::new();
    let root = directory.path();
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let mut sources = sources_in(root);
    sources.fleet_host = Some("127.0.0.1".into());
    sources.fleet_port = listener.local_addr().unwrap().port();
    sources.trust = Trust::Only(Authority::new().pem);
    let (key, mut executor) = at_ten_past(root, sources);
    let request = signed_request(&key, "connectivity_check", "check", json!({}));
    let result = within_seven_seconds(move || answer(&mut executor, &request));
    assert_eq!(result["output"]["checks"][2]["name"], "fleet_tls");
    assert_eq!(result["output"]["checks"][2]["error"], "tls", "{result}");
}

#[test]
fn a_runner_that_reads_nothing_is_given_up() {
    let directory = TempDir::new();
    let socket = directory.path().join("s");
    let listener = UnixListener::bind(&socket).unwrap();
    // Far more than the socket buffers, so that the write has to wait.
    let command = "x".repeat(8 * 1024 * 1024);
    let failed =
        within_seven_seconds(move || maintenance::run_shell(&socket, &command, 1).is_err());
    assert!(failed);
    drop(listener);
}

/// macOS refuses at once when the queue is full; only Linux lets `connect` wait.
#[cfg(target_os = "linux")]
#[test]
fn a_runner_that_accepts_no_connection_is_given_up() {
    let directory = TempDir::new();
    let socket = directory.path().join("s");
    let listener = UnixListener::bind(&socket).unwrap();
    rustix::net::listen(&listener, 0).unwrap();
    let _queued = UnixStream::connect(&socket).unwrap();
    let kind = within_seven_seconds(move || {
        maintenance::run_shell(&socket, "true", 1)
            .unwrap_err()
            .kind()
    });
    assert_eq!(kind, std::io::ErrorKind::TimedOut);
}

/// The same signed request under another request id.
fn numbered(key: &SigningKey, number: u32) -> MaintenanceRequest {
    let mut request = signed_request(key, "self_test", "check", json!({}));
    request.request_id = format!("{number:032x}");
    request
}

fn revocation(number: u32, grant_id: &str) -> MaintenanceRequest {
    serde_json::from_value(json!({
        "request_id": format!("{number:032x}"), "expires_at": "2026-12-24T12:00:00Z",
        "tool": null, "grant": null, "revoke_grant_id": grant_id,
        "lines": null, "command": null, "output": null,
    }))
    .unwrap()
}

#[test]
fn a_revocation_that_cannot_be_stored_still_counts() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let state = root.join("state/maintenance_state.json");
    std::fs::write(&state, "torn").unwrap();
    let revoke = revocation(1, &"a".repeat(32));
    assert_eq!(answer(&mut executor, &revoke)["ok"], false);
    std::fs::remove_file(&state).unwrap();
    assert_eq!(
        answer(&mut executor, &numbered(&key, 2))["rejection"],
        "revoked"
    );
    // Delivered again, it is stored and confirmed.
    assert_eq!(answer(&mut executor, &revoke)["ok"], true);
    assert!(
        std::fs::read_to_string(&state)
            .unwrap()
            .contains(&"a".repeat(32))
    );
}

#[test]
fn a_full_revocation_list_forgets_nothing() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let revoked: serde_json::Map<_, _> = (0..1000)
        .map(|n| (format!("{n:032x}"), json!("2026-12-23T13:00:00+00:00")))
        .collect();
    let state = json!({"seen": {}, "revoked": revoked}).to_string();
    std::fs::write(root.join("state/maintenance_state.json"), state).unwrap();
    assert_eq!(
        answer(&mut executor, &revocation(1, &"a".repeat(32)))["ok"],
        true
    );
    assert_eq!(
        answer(&mut executor, &numbered(&key, 2))["rejection"],
        "not_configured"
    );
}

#[test]
fn a_request_that_claims_to_live_for_hours_is_refused() {
    let directory = TempDir::new();
    let root = directory.path();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let mut request = numbered(&key, 1);
    request.expires_at = serde_json::from_value(json!("2026-12-23T18:00:00Z")).unwrap();
    assert_eq!(
        answer(&mut executor, &request)["rejection"],
        "request_expired"
    );
}

#[test]
fn a_linked_resolver_file_is_read() {
    let directory = TempDir::new();
    let root = directory.path();
    std::fs::write(root.join("real.conf"), "nameserver 192.0.2.53\n").unwrap();
    std::os::unix::fs::symlink("real.conf", root.join("resolv.conf")).unwrap();
    std::fs::write(root.join("route"), "Iface\tDestination\n").unwrap();
    std::fs::create_dir(root.join("net")).unwrap();
    let (key, mut executor) = at_ten_past(root, sources_in(root));
    let request = signed_request(&key, "network", "see", json!({}));
    let result = answer(&mut executor, &request);
    assert_eq!(result["output"]["dns_servers"], 1, "{result}");
}

#[test]
fn the_apartment_is_pinned_at_the_first_token() {
    let directory = TempDir::new();
    let token = |apartment: &str| format!("agent_{apartment}_{}", "a".repeat(43));
    let pinned = |apartment: &str| {
        fleet_agent::registration::pinned_apartment_id(directory.path(), &token(apartment)).unwrap()
    };
    assert_eq!(pinned("flat-1").as_deref(), Some("flat-1"));
    assert_eq!(pinned("flat-2"), None);
    assert_eq!(pinned("flat-1").as_deref(), Some("flat-1"));
}

//! Replays what the Python agent did (`fixtures/generate.py`).

mod common;

use std::path::Path;

use common::TempDir;
use fleet_agent::{
    commands, docker, gateway_config, log_filter, pytext, registration, sources, state,
    storage_wear, thermoctl_reader,
};
use fleet_protocol::Z2mExternalConfig;
use serde_json::Value;

fn load(name: &str) -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("fixtures")
        .join(name);
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn text(value: &Value) -> &str {
    value.as_str().unwrap()
}

fn texts(value: &Value) -> Vec<String> {
    value
        .as_array()
        .unwrap()
        .iter()
        .map(|item| text(item).to_owned())
        .collect()
}

#[test]
fn log_filter_matches_python() {
    let cases = load("log_filter.json");
    assert!(cases.len() > 2000);
    for case in cases {
        let result = log_filter::filter_log_lines(&[text(&case["line"]).to_owned()]);
        assert_eq!(
            (result.lines, result.dropped),
            (texts(&case["kept"]), case["dropped"].as_u64().unwrap()),
            "{:?}",
            case["line"]
        );
    }
}

#[test]
fn image_sources_match_python() {
    for case in load("sources.json") {
        let image = text(&case["image"]);
        assert_eq!(
            sources::normalize_repository(image).as_deref(),
            case["normalized"].as_str(),
            "{image:?}"
        );
        let matching: Vec<String> = sources::ALLOWED_SOURCES
            .iter()
            .filter(|(service, _)| sources::image_repo_matches_source(service, image))
            .map(|(service, _)| (*service).to_owned())
            .collect();
        assert_eq!(matching, texts(&case["services"]), "{image:?}");
    }
}

#[test]
fn gateway_config_matches_python() {
    let directory = common::TempDir::new();
    let release = directory.path().join("hosts");
    for case in load("gateway_config.json") {
        let config: Z2mExternalConfig = serde_json::from_value(case["config"].clone()).unwrap();
        std::fs::write(&release, text(&case["hosts"])).unwrap();
        let allowed =
            gateway_config::check_config(&config, &texts(&case["mounts"]), &release).is_ok();
        assert_eq!(allowed, case["allowed"].as_bool().unwrap(), "{case}");
        let env = gateway_config::managed_env(&config);
        let current = texts(&case["current"]);
        let as_object = |pairs: &[(String, String)]| {
            Value::Object(
                pairs
                    .iter()
                    .map(|(k, v)| (k.clone(), Value::String(v.clone())))
                    .collect(),
            )
        };
        assert_eq!(as_object(&env), case["env"], "{case}");
        let mut found = gateway_config::managed_env_of(&current);
        found.sort();
        assert_eq!(as_object(&found), case["of"], "{case}");
        let merged = gateway_config::merge_env(&current, &env);
        let expected = texts(&case["merged"]);
        assert_eq!(merged, expected, "{case}");
    }
}

#[test]
fn line_splitting_and_stripping_match_python() {
    for case in load("text.json") {
        let input = text(&case["text"]);
        assert_eq!(
            pytext::splitlines(input),
            texts(&case["lines"]),
            "{input:?}"
        );
        assert_eq!(pytext::strip(input), text(&case["stripped"]), "{input:?}");
    }
}

#[test]
fn retry_after_matches_python() {
    for case in load("retry_after.json") {
        let value = registration::parse_and_clamp_retry_after(
            case["raw"].as_str(),
            case["default"].as_f64().unwrap(),
        );
        assert_eq!(value, case["value"].as_f64().unwrap(), "{case}");
    }
}

#[test]
fn apartment_from_token_matches_python() {
    for case in load("tokens.json") {
        assert_eq!(
            registration::apartment_id_from_token(text(&case["token"])).as_deref(),
            case["apartment"].as_str(),
            "{case}"
        );
    }
}

fn make_tree(root: &Path, tree: &Value) {
    for (name, content) in tree.as_object().unwrap() {
        let path = root.join(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text(content)).unwrap();
    }
}

#[test]
fn storage_wear_matches_python() {
    for case in load("storage.json") {
        let directory = TempDir::new();
        make_tree(directory.path(), &case["tree"]);
        let report = storage_wear::read_storage_report(
            directory.path(),
            case["extcsd"].as_str(),
            None,
            None,
        );
        assert_eq!(
            serde_json::to_value(report).unwrap(),
            case["report"],
            "{case}"
        );
    }
}

#[test]
fn thermoctl_answers_are_read_like_python() {
    for case in load("thermoctl.json") {
        let status = u16::try_from(case["status"].as_u64().unwrap()).unwrap();
        let snapshot =
            thermoctl_reader::snapshot_from_response(status, text(&case["body"]).as_bytes());
        let got = serde_json::json!({
            "status": case["status"],
            "body": case["body"],
            "thermoctl": snapshot.thermoctl,
            "control": snapshot.control,
            "devices": snapshot.devices,
            "open_faults": snapshot.open_faults,
        });
        assert_eq!(got, case, "{}", case["body"]);
    }
}

#[test]
fn system_values_match_python() {
    for case in load("system.json") {
        let directory = TempDir::new();
        std::fs::write(directory.path().join("meminfo"), text(&case["meminfo"])).unwrap();
        if let Some(uptime) = case["uptime"].as_str() {
            std::fs::write(directory.path().join("uptime"), uptime).unwrap();
        }
        let missing = directory.path().join("missing");
        let state = thermoctl_reader::read_system_state(directory.path(), &missing, None);
        assert_eq!(
            serde_json::to_value(state).unwrap(),
            case["state"],
            "{case}"
        );
    }
}

#[test]
fn the_heartbeat_buffer_is_written_byte_for_byte_as_python_writes_it() {
    for case in load("heartbeat_buffer.json") {
        let file = text(&case["file"]);
        let beats: Vec<fleet_protocol::Heartbeat> = serde_json::from_str(file).unwrap();
        assert_eq!(serde_json::to_string(&beats).unwrap(), file);
    }
}

fn unhex(text: &str) -> Vec<u8> {
    (0..text.len())
        .step_by(2)
        .map(|at| u8::from_str_radix(&text[at..at + 2], 16).unwrap())
        .collect()
}

#[test]
fn the_event_stream_is_split_like_httpx_sse_does() {
    for case in load("sse.json") {
        let mut decoder = commands::SseDecoder::default();
        let mut events = Vec::new();
        for chunk in texts(&case["chunks"]) {
            events.extend(decoder.feed(&unhex(&chunk)).unwrap());
        }
        events.extend(decoder.finish());
        let got: Vec<Value> = events
            .into_iter()
            .map(|event| serde_json::json!([event.event, event.data, event.id]))
            .collect();
        assert_eq!(Value::from(got), case["events"], "{case}");
    }
}

#[test]
fn command_events_are_classified_like_python() {
    for case in load("command_events.json") {
        let (rejected, id, command) = match commands::parse_command_event(text(&case["raw"])) {
            commands::Item::Command(command) => (
                false,
                Some(command.id.clone()),
                serde_json::to_value(command).unwrap(),
            ),
            commands::Item::Rejected { id, .. } => (true, id, Value::Null),
            other => panic!("{other:?}"),
        };
        assert_eq!(rejected, case["rejected"].as_bool().unwrap(), "{case}");
        assert_eq!(id.as_deref(), case["id"].as_str(), "{case}");
        assert_eq!(command, case["command"], "{case}");
    }
}

#[test]
fn state_files_are_written_byte_for_byte_as_python_writes_them() {
    for case in load("state_files.json") {
        let file = text(&case["file"]);
        let directory = TempDir::new();
        let path = directory.path().join("file");
        let written = || std::fs::read_to_string(&path).unwrap();
        match text(&case["kind"]) {
            "held" => {
                let event: fleet_protocol::DesiredStateEvent = serde_json::from_str(file).unwrap();
                state::save_held_desired_state(&path, &event).unwrap();
                assert_eq!(written(), file);
                assert_eq!(state::load_held_desired_state(&path), Some(event));
            }
            "rollback" => {
                let record = state::FailedRollback {
                    revision: case["revision"].as_u64().unwrap(),
                    service: text(&case["service"]).into(),
                    digest: text(&case["digest"]).into(),
                };
                state::save_failed_rollback(&path, Some(&record)).unwrap();
                assert_eq!(written(), file);
                assert_eq!(state::load_failed_rollback(&path), Some(record));
            }
            "swap" => {
                let swap = state::PendingSwap {
                    service: "thermoctl".into(),
                    previous_digest: text(&case["digest"]).into(),
                    new_digest: text(&case["digest"]).into(),
                    since: case["since"].as_f64().unwrap(),
                };
                state::save_pending_swap(&path, Some(&swap)).unwrap();
                assert_eq!(written(), file);
                assert_eq!(state::load_pending_swap(&path).unwrap(), Some(swap));
            }
            "device_config" => {
                if let Some(pair) = case["watchdog"].as_array() {
                    let content =
                        format!("desired={}\nproven={}\n", text(&pair[0]), text(&pair[1]));
                    std::fs::write(&path, content).unwrap();
                }
                let now: jiff::Timestamp = "2026-12-23T10:00:00.000005Z".parse().unwrap();
                let bytes = state::device_config_snapshot(
                    text(&case["apartment"]),
                    "0.1.0-dev",
                    now,
                    Some(&path),
                );
                assert_eq!(String::from_utf8(bytes).unwrap(), file);
            }
            other => panic!("{other}"),
        }
    }
}

#[test]
fn engine_log_streams_are_split_like_python_does() {
    for case in load("demux.json") {
        let keys: Vec<&String> = case.as_object().unwrap().keys().collect();
        let raw = unhex(text(&case["raw"]));
        assert_eq!(
            docker::demultiplex(&raw),
            texts(&case["lines"]),
            "{keys:?} {case}"
        );
    }
}

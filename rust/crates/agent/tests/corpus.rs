//! Replays what the Python agent did (`fixtures/generate.py`).

mod common;

use std::path::Path;

use fleet_agent::{gateway_config, log_filter, pytext, registration, sources};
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

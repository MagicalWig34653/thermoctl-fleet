//! The command line against what Python's argparse produced.

use std::path::Path;

use fleet_agent::cli::{self, Invocation, Refused};
use serde_json::Value;

fn arguments(case: &Value) -> Vec<String> {
    case["argv"]
        .as_array()
        .unwrap()
        .iter()
        .map(|value| value.as_str().unwrap().to_owned())
        .collect()
}

#[test]
fn options_and_defaults_match_python() {
    let cases: Vec<Value> = serde_json::from_str(include_str!("../fixtures/cli.json")).unwrap();
    assert!(!cases.is_empty());
    for case in &cases {
        let parsed = &case["parsed"];
        let environment = case["env"].as_str().map(str::to_owned);
        let same = |found: &Path, name: &str| {
            assert_eq!(
                found,
                Path::new(parsed[name].as_str().unwrap()),
                "{name}: {case}"
            );
        };
        match cli::parse(&arguments(case), environment).unwrap() {
            Invocation::Register {
                registration_file,
                data_dir,
            } => {
                same(&registration_file, "registration_file");
                same(&data_dir, "data_dir");
            }
            Invocation::Run(settings) => {
                same(&settings.registration_file, "registration_file");
                same(&settings.data_dir, "data_dir");
                same(&settings.watchdog_state_path, "watchdog_state_file");
                same(&settings.led_status_path, "led_status_file");
                same(&settings.health_report_path, "health_report_file");
                same(&settings.backup_recipients_file, "backup_recipients_file");
                same(&settings.backup_staging_dir, "backup_staging_dir");
                same(&settings.zigbee_snapshot_path, "zigbee_snapshot_file");
                same(&settings.thermoctl_db_path, "thermoctl_db_file");
                same(&settings.zigbee2mqtt_dir, "zigbee2mqtt_dir");
                same(&settings.restore_staging_dir, "restore_staging_dir");
                same(
                    &settings.restore_mover_status_path,
                    "restore_mover_status_file",
                );
                same(
                    &settings.maintenance_public_key_path,
                    "maintenance_public_key",
                );
                assert_eq!(
                    settings.apartment_id.as_deref(),
                    parsed["apartment_id"].as_str()
                );
                assert_eq!(
                    settings.thermoctl_url,
                    parsed["thermoctl_url"].as_str().unwrap()
                );
                assert_eq!(
                    settings.thermoctl_token_file.as_deref(),
                    parsed["thermoctl_token_file"].as_str().map(Path::new)
                );
                assert_eq!(
                    settings.restore_poll_interval_s,
                    parsed["restore_poll_interval_s"].as_f64().unwrap()
                );
            }
        }
    }
}

#[test]
fn anything_else_is_refused_without_running() {
    let parse = |line: &str| {
        let words: Vec<String> = line.split_whitespace().map(str::to_owned).collect();
        cli::parse(&words, None).map(|_| ())
    };
    assert_eq!(parse(""), Err(Refused::NoCommand));
    for line in [
        "start",
        "run --insecure true",
        "run extra",
        "run --data-dir",
        "run --data-dir --apartment-id x",
        "run --restore-poll-interval-s soon",
        "register --apartment-id x",
    ] {
        assert!(matches!(parse(line), Err(Refused::Usage(_))), "{line}");
    }
}

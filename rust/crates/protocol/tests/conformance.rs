//! Runs every case of `rust/fixtures/protocol/`, generated from the pydantic
//! models by `tools/rust_protocol_fixtures.py`.

use std::collections::BTreeSet;
use std::path::PathBuf;

use fleet_protocol::*;
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};

fn fixtures() -> Vec<(String, Value)> {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../fixtures/protocol");
    let mut files: Vec<_> = std::fs::read_dir(dir)
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .collect();
    files.sort();
    files
        .into_iter()
        .map(|path| {
            let module = path.file_stem().unwrap().to_str().unwrap().to_owned();
            let text = std::fs::read_to_string(&path).unwrap();
            (module, serde_json::from_str(&text).unwrap())
        })
        .collect()
}

/// Expands the compact notation documented in the generator.
fn expand(value: &Value, index: u64) -> Value {
    match value {
        Value::Object(map) => {
            if let Some(spec) = map.get("$str") {
                let unit = spec[0].as_str().unwrap();
                return unit.repeat(spec[1].as_u64().unwrap() as usize).into();
            }
            if let Some(spec) = map.get("$list") {
                let count = spec[1].as_u64().unwrap();
                return (0..count).map(|i| expand(&spec[0], i)).collect();
            }
            if let Some(offset) = map.get("$i") {
                return (index + offset.as_u64().unwrap()).into();
            }
            if let Some(count) = map.get("$pairs") {
                return (0..500u64)
                    .flat_map(|a| (a + 1..500).map(move |b| (a, b)))
                    .take(count.as_u64().unwrap() as usize)
                    .map(|(a, b)| json!({"source": a, "target": b, "lqi": 1}))
                    .collect();
            }
            map.iter()
                .map(|(key, item)| (key.clone(), expand(item, index)))
                .collect::<serde_json::Map<_, _>>()
                .into()
        }
        Value::Array(items) => items.iter().map(|item| expand(item, index)).collect(),
        Value::String(text) => text.replace("{i}", &index.to_string()).into(),
        other => other.clone(),
    }
}

fn roundtrip<T: Serialize + DeserializeOwned>(input: &str) -> Result<Value, String> {
    let model: T = serde_json::from_str(input).map_err(|error| error.to_string())?;
    Ok(serde_json::to_value(&model).unwrap())
}

macro_rules! models {
    ($($name:literal => $type:ty),+ $(,)?) => {
        const MODELS: &[(&str, fn(&str) -> Result<Value, String>)] =
            &[$(($name, roundtrip::<$type>)),+];
    };
}

models! {
    "backups.BackupUploadAccepted" => BackupUploadAccepted,
    "commands.Command" => Command,
    "commands.CommandResult" => CommandResult,
    "commands.LogExcerpt" => LogExcerpt,
    "desired_state.ServiceState" => ServiceState,
    "desired_state.Services" => Services,
    "desired_state.UpdateWindow" => UpdateWindow,
    "desired_state.Z2mExternalConfig" => Z2mExternalConfig,
    "desired_state.DesiredState" => DesiredState,
    "desired_state.DesiredStateEvent" => DesiredStateEvent,
    "desired_state.DesiredStateOutcomeReport" => DesiredStateOutcomeReport,
    "diagnostics.DiagnosticBundleUploadAccepted" => DiagnosticBundleUploadAccepted,
    "events.Event" => Event,
    "events.FaultEvent" => FaultEvent,
    "external.ExternalPairRequest" => external::ExternalPairRequest,
    "external.ExternalPairAccepted" => external::ExternalPairAccepted,
    "external.ExternalStatusReport" => external::ExternalStatusReport,
    "external.ExternalBackupRequestState" => external::ExternalBackupRequestState,
    "external.ExternalBackupAccepted" => external::ExternalBackupAccepted,
    "heartbeat.OpenFault" => OpenFault,
    "heartbeat.ThermoctlState" => ThermoctlState,
    "heartbeat.ControlState" => ControlState,
    "heartbeat.PerDeviceState" => PerDeviceState,
    "heartbeat.DeviceState" => DeviceState,
    "heartbeat.SystemState" => SystemState,
    "heartbeat.FleetPathReport" => heartbeat::FleetPathReport,
    "heartbeat.StorageReport" => heartbeat::StorageReport,
    "heartbeat.Heartbeat" => Heartbeat,
    "inventory.Property" => Property,
    "inventory.Apartment" => Apartment,
    "inventory.Device" => Device,
    "inventory.Assignment" => Assignment,
    "maintenance.MaintenanceGrant" => maintenance::MaintenanceGrant,
    "maintenance.SignedGrant" => maintenance::SignedGrant,
    "maintenance.MaintenanceRequest" => maintenance::MaintenanceRequest,
    "maintenance.ServiceState" => maintenance::ServiceState,
    "maintenance.ServicesOutput" => maintenance::ServicesOutput,
    "maintenance.SystemStatusOutput" => maintenance::SystemStatusOutput,
    "maintenance.NetworkInterface" => maintenance::NetworkInterface,
    "maintenance.NetworkOutput" => maintenance::NetworkOutput,
    "maintenance.ZigbeeNode" => maintenance::ZigbeeNode,
    "maintenance.ZigbeeOutput" => maintenance::ZigbeeOutput,
    "maintenance.LogsOutput" => maintenance::LogsOutput,
    "maintenance.CheckItem" => maintenance::CheckItem,
    "maintenance.CheckOutput" => maintenance::CheckOutput,
    "maintenance.ShellOutput" => maintenance::ShellOutput,
    "maintenance.ControlProbeOutput" => maintenance::ControlProbeOutput,
    "maintenance.ControlProbeStatusOutput" => maintenance::ControlProbeStatusOutput,
    "maintenance.MaintenanceResult" => maintenance::MaintenanceResult,
    "registration.AgentRegistrationFile" => AgentRegistrationFile,
    "registration.RegistrationRequest" => RegistrationRequest,
    "registration.RegistrationConfirmation" => RegistrationConfirmation,
    "registration.RegistrationAccepted" => RegistrationAccepted,
    "registration.TokenChallenge" => TokenChallenge,
    "registration.TokenRequest" => TokenRequest,
    "registration.TokenIssued" => TokenIssued,
    "restore.AgeRecipientReport" => AgeRecipientReport,
    "restore.PendingRestore" => PendingRestore,
    "restore.RestoreResult" => RestoreResult,
    "zigbee_topology.TopologyNode" => zigbee_topology::TopologyNode,
    "zigbee_topology.TopologyLink" => zigbee_topology::TopologyLink,
    "zigbee_topology.ZigbeeTopology" => zigbee_topology::ZigbeeTopology,
}

fn short(value: &impl std::fmt::Display) -> String {
    value.to_string().chars().take(300).collect()
}

#[test]
fn every_model_case_matches_pydantic() {
    let mut failures = Vec::new();
    let mut seen = BTreeSet::new();
    for (module, fixture) in fixtures() {
        for (model, cases) in fixture["models"].as_object().unwrap() {
            let name = format!("{module}.{model}");
            let Some((_, check)) = MODELS.iter().find(|(known, _)| *known == name) else {
                failures.push(format!("{name}: not ported"));
                continue;
            };
            for case in cases["accepted"].as_array().unwrap() {
                let input = expand(&case["input"], 0);
                let wanted = if case["same"] == true {
                    input.clone()
                } else {
                    expand(&case["output"], 0)
                };
                match check(&input.to_string()) {
                    Ok(got) if got == wanted => {}
                    Ok(got) => failures.push(format!(
                        "{name} [{}]: got {} wanted {}",
                        case["name"],
                        short(&got),
                        short(&wanted)
                    )),
                    Err(error) => {
                        failures.push(format!(
                            "{name} [{}]: rejected: {}",
                            case["name"],
                            short(&error)
                        ));
                    }
                }
            }
            for case in cases["rejected"].as_array().unwrap() {
                if check(&expand(&case["input"], 0).to_string()).is_ok() {
                    failures.push(format!("{name} [{}]: accepted", case["name"]));
                }
            }
            seen.insert(name);
        }
    }
    for (name, _) in MODELS {
        assert!(seen.contains(*name), "{name} has no fixtures");
    }
    let total = failures.len();
    failures.truncate(60);
    assert!(total == 0, "{total} failures:\n{}", failures.join("\n"));
}

fn call(function: &str, args: &[Value]) -> Result<Value, String> {
    let text = |index: usize| args[index].as_str().unwrap();
    let bytes = || -> Vec<u8> {
        let hex = text(0);
        (0..hex.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
            .collect()
    };
    let hex = |raw: Vec<u8>| -> Value {
        raw.iter()
            .map(|b| format!("{b:02x}"))
            .collect::<String>()
            .into()
    };
    let err = |error: ValidationError| error.to_string();
    Ok(match function {
        "normalize_pairing_code" => json!(external::normalize_pairing_code(text(0))),
        "format_pairing_code" => external::format_pairing_code(text(0)).into(),
        "fault_kind_from_key" => json!(fault_kind_from_key(text(0))),
        "fault_event_from_event" => {
            let event: Event = serde_json::from_value(args[0].clone()).unwrap();
            let received = serde_json::from_value(args[1].clone()).unwrap();
            json!(fault_event_from_event(&event, received))
        }
        "encode_bytes" => registration::encode_bytes(&bytes()).into(),
        "decode_bytes" => hex(registration::decode_bytes(text(0)).map_err(err)?),
        "verification_code_for" => verification_code_for(text(0)).map_err(err)?.into(),
        "encode_signature" => maintenance::encode_signature(&bytes()).into(),
        "decode_signature" => hex(maintenance::decode_signature(text(0)).map_err(err)?),
        "grant_signing_message" => String::from_utf8(maintenance::grant_signing_message(text(0)))
            .unwrap()
            .into(),
        "SignedGrant.grant" => {
            let signed: maintenance::SignedGrant =
                serde_json::from_value(json!({"payload": text(0), "signature": "A".repeat(86)}))
                    .unwrap();
            json!(signed.grant().map_err(|error| error.to_string())?)
        }
        "Z2mExternalConfig.enabled" => {
            let config: Z2mExternalConfig =
                serde_json::from_value(json!({"host": text(0)})).unwrap();
            config.enabled().into()
        }
        "ZigbeeTopology.measured_lqi" | "ZigbeeTopology.worst_lqi" => {
            let topology: zigbee_topology::ZigbeeTopology =
                serde_json::from_value(args[0].clone()).unwrap();
            if function.ends_with("worst_lqi") {
                json!(topology.worst_lqi())
            } else {
                json!(topology.measured_lqi())
            }
        }
        other => panic!("{other} is not ported"),
    })
}

#[test]
fn every_helper_case_matches_python() {
    for (_, fixture) in fixtures() {
        for (function, cases) in fixture["functions"].as_object().unwrap() {
            for case in cases.as_array().unwrap() {
                let got = call(function, case["args"].as_array().unwrap());
                if case["error"] == true {
                    assert!(got.is_err(), "{function} {case}");
                } else {
                    assert_eq!(got, Ok(case["result"].clone()), "{function} {case}");
                }
            }
        }
    }
}

macro_rules! constants {
    ($module:ident: $($name:ident),* $(,)?) => {
        (stringify!($module), vec![$((stringify!($name), json!($module::$name))),*])
    };
}

#[test]
fn constants_and_enum_values_match() {
    let secs = |duration: std::time::Duration| duration.as_secs();
    let text = |raw: &[u8]| String::from_utf8(raw.to_vec()).unwrap();
    let mut ported = vec![
        constants!(commands: MIN_FETCH_LOGS_LINES, MAX_FETCH_LOGS_LINES,
            DEFAULT_FETCH_LOGS_LINES, MAX_LOG_EXCERPT_LINES, COMMANDS_SSE_PING_INTERVAL_S,
            MAX_LOG_LINE_LENGTH),
        constants!(diagnostics: MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES),
        constants!(external: PAIRING_CODE_ALPHABET, PAIRING_CODE_LENGTH, PAIRING_CODE_GROUP,
            MAX_VERSION_LENGTH, MAX_ROOM_COUNT),
        constants!(heartbeat: MAX_CATCH_UP_HEARTBEATS, MAX_PER_DEVICE_ENTRIES, MAX_TEXT_LENGTH),
        constants!(registration: ED25519_PUBLIC_KEY_BYTES, ED25519_SIGNATURE_BYTES,
            MIN_NONCE_BYTES),
        constants!(restore: MAX_KEY_BLOCK_B64_LENGTH),
        constants!(version: PROTOCOL_VERSION),
        constants!(zigbee_topology: MAX_NODES, MAX_LINKS, MAX_REPORT_BYTES, WEAK_BELOW, GOOD_FROM),
    ];
    ported.push((
        "backups",
        vec![
            (
                "MAX_BACKUP_UPLOAD_BYTES",
                json!(backups::MAX_BACKUP_UPLOAD_BYTES),
            ),
            ("AGE_HEADER_MAGIC", json!(text(backups::AGE_HEADER_MAGIC))),
        ],
    ));
    {
        use maintenance::*;
        let classes: serde_json::Map<String, Value> = MaintenanceTool::ALL
            .iter()
            .map(|tool| (tool.as_str().to_owned(), json!(tool.class())))
            .collect();
        ported.push((
            "maintenance",
            vec![
                (
                    "GRANT_SIGNATURE_CONTEXT",
                    json!(text(GRANT_SIGNATURE_CONTEXT)),
                ),
                (
                    "DEFAULT_GRANT_DURATION",
                    json!(secs(DEFAULT_GRANT_DURATION)),
                ),
                ("MAX_GRANT_DURATION", json!(secs(MAX_GRANT_DURATION))),
                (
                    "MAX_SHELL_GRANT_DURATION",
                    json!(secs(MAX_SHELL_GRANT_DURATION)),
                ),
                (
                    "MAX_FIX_GRANT_DURATION",
                    json!(secs(MAX_FIX_GRANT_DURATION)),
                ),
                ("MAX_PROBE_OUTPUT", json!(MAX_PROBE_OUTPUT)),
                ("SHELL_COMMAND_TIMEOUT_S", json!(SHELL_COMMAND_TIMEOUT_S)),
                ("MAX_SHELL_COMMAND_LENGTH", json!(MAX_SHELL_COMMAND_LENGTH)),
                ("MAX_SHELL_OUTPUT_BYTES", json!(MAX_SHELL_OUTPUT_BYTES)),
                ("GRANT_CLOCK_SKEW", json!(secs(GRANT_CLOCK_SKEW))),
                (
                    "MAINTENANCE_REQUEST_EXPIRY",
                    json!(secs(MAINTENANCE_REQUEST_EXPIRY)),
                ),
                ("MAX_LOG_LINES", json!(MAX_LOG_LINES)),
                ("MAX_LOG_LINE_LENGTH", json!(MAX_LOG_LINE_LENGTH)),
                ("MCP_SERVER_NAME", json!(MCP_SERVER_NAME)),
                ("MCP_TOKEN_PREFIX", json!(MCP_TOKEN_PREFIX)),
                ("SERVICE_NAMES", json!(SERVICE_NAMES)),
                ("TOOL_CLASSES", classes.into()),
            ],
        ));
    }

    macro_rules! values {
        ($($type:ty => $name:literal),* $(,)?) => {
            [$(($name, json!(<$type>::ALL))),*]
        };
    }
    let enums = values!(
        BackupKind => "backups.BackupKind",
        CommandType => "commands.CommandType",
        external::ExternalPlatform => "external.ExternalPlatform",
        external::ExternalHealth => "external.ExternalHealth",
        FaultKind => "heartbeat.FaultKind",
        heartbeat::FleetPath => "heartbeat.FleetPath",
        heartbeat::PathState => "heartbeat.PathState",
        heartbeat::StorageMedium => "heartbeat.StorageMedium",
        ApartmentState => "inventory.ApartmentState",
        DeviceLifecycle => "inventory.DeviceLifecycle",
        maintenance::ToolClass => "maintenance.ToolClass",
        maintenance::MaintenanceTool => "maintenance.MaintenanceTool",
        maintenance::RejectionReason => "maintenance.RejectionReason",
    );

    let mut seen = BTreeSet::new();
    for (module, fixture) in fixtures() {
        let ours = ported.iter().find(|(name, _)| *name == module);
        let ours: serde_json::Map<String, Value> = ours
            .map(|(_, list)| {
                list.iter()
                    .map(|(n, v)| ((*n).to_owned(), v.clone()))
                    .collect()
            })
            .unwrap_or_default();
        assert_eq!(Value::Object(ours), fixture["constants"], "{module}");
        for (name, values) in fixture["enums"].as_object().unwrap() {
            let name = format!("{module}.{name}");
            let found = enums.iter().find(|(known, _)| *known == name);
            assert_eq!(found.map(|(_, v)| v), Some(values), "{name}");
            seen.insert(name);
        }
    }
    assert_eq!(seen.len(), enums.len());
}

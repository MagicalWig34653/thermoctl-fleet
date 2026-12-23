//! What the fixtures cannot show: nothing sensitive in error texts or `Debug`,
//! and nothing invalid leaves through `Serialize`.

use fleet_protocol::external::{ExternalPairAccepted, ExternalPairRequest};
use fleet_protocol::maintenance::{
    LogSource, LogsOutput, MaintenanceRequest, ShellOutput, SignedGrant, ZigbeeNode,
};
use fleet_protocol::*;
use serde::de::DeserializeOwned;
use serde_json::{Value, json};

const SECRET: &str = "SECRET-918273645";

fn error<T: DeserializeOwned + std::fmt::Debug>(input: Value) -> String {
    serde_json::from_str::<T>(&input.to_string())
        .unwrap_err()
        .to_string()
}

#[test]
fn parse_errors_never_repeat_the_input() {
    let excerpt = json!({"command_id": "a", "lines": SECRET, "dropped_lines": 0, "source": "s",
        "captured_at": "2026-01-01T00:00:00Z"});
    let grant = SignedGrant {
        payload: json!({ SECRET: 1 }).to_string(),
        signature: "s".to_owned(),
    };
    for text in [
        error::<LogExcerpt>(excerpt),
        error::<ExternalPairAccepted>(json!({"instance_id": 1, "token": 918_273_645})),
        error::<ExternalPairAccepted>(json!({"instance_id": 1, "token": "t", SECRET: 1})),
        error::<TokenIssued>(json!(SECRET)),
        grant.grant().unwrap_err().to_string(),
    ] {
        assert!(!text.contains("918273645"), "{text}");
        assert!(text.contains("invalid "), "{text}");
    }
}

#[test]
fn debug_output_hides_secrets_and_content() {
    let parse = |value: Value| value.to_string();
    let registration = json!({"fleet_address": "https://a.example", "registration_code": SECRET,
        "public_key": "k"});
    let shell = json!({"kind": "shell", "exit_code": 0, "timed_out": false, "truncated": false,
        "duration_ms": 1, "output": SECRET});
    let excerpt = json!({"command_id": "a", "lines": [SECRET], "dropped_lines": 0, "source": "s",
        "captured_at": "2026-01-01T00:00:00Z"});
    let logs = json!({"kind": "logs", "source": LogSource::ALL[0], "lines": [SECRET],
        "dropped_lines": 0});
    let request = MaintenanceRequest {
        request_id: "r".to_owned(),
        expires_at: serde_json::from_value(json!("2026-01-01T00:00:00Z")).unwrap(),
        tool: None,
        grant: Some(SignedGrant {
            payload: SECRET.to_owned(),
            signature: SECRET.to_owned(),
        }),
        lines: None,
        revoke_grant_id: None,
        command: Some(SECRET.to_owned()),
        output: None,
    };
    let pairing = ExternalPairRequest {
        pairing_code: SECRET.to_owned(),
        thermoctl_version: "1".to_owned(),
        platform: serde_json::from_value(json!("standalone")).unwrap(),
    };
    for text in [
        format!(
            "{:?}",
            serde_json::from_str::<AgentRegistrationFile>(&parse(registration.clone())).unwrap()
        ),
        format!(
            "{:?}",
            serde_json::from_str::<RegistrationRequest>(&parse(registration)).unwrap()
        ),
        format!(
            "{:?}",
            serde_json::from_str::<ShellOutput>(&parse(shell)).unwrap()
        ),
        format!(
            "{:?}",
            serde_json::from_str::<LogExcerpt>(&parse(excerpt)).unwrap()
        ),
        format!(
            "{:?}",
            serde_json::from_str::<TokenIssued>(&parse(json!({"token": SECRET}))).unwrap()
        ),
        format!(
            "{:?}",
            serde_json::from_str::<LogsOutput>(&parse(logs)).unwrap()
        ),
        format!("{:?}", request.grant),
        format!("{request:?}"),
        format!("{pairing:?}"),
    ] {
        assert!(!text.contains("918273645"), "{text}");
    }
}

#[test]
fn invalid_values_cannot_be_serialized() {
    let empty = TokenIssued {
        token: String::new(),
    };
    assert!(serde_json::to_string(&empty).is_err());
    let filled = TokenIssued {
        token: "t".to_owned(),
    };
    assert_eq!(serde_json::to_string(&filled).unwrap(), r#"{"token":"t"}"#);
}

#[test]
fn floats_beyond_64_bits_are_no_integers() {
    let node = |number: &str| {
        serde_json::from_str::<ZigbeeNode>(&format!(
            r#"{{"number":{number},"role":"coordinator"}}"#
        ))
    };
    assert!(node("1.0").is_ok());
    assert!(node("1e19").is_err());
}

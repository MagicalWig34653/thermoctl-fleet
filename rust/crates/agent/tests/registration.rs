//! Port of the core of `tests/test_agent_registration.py`,
//! `test_agent_token_rotation.py`, `test_agent_reauth_backoff.py` and
//! `test_agent_encryption.py`.

mod common;

use std::io::Read;
use std::os::unix::fs::{PermissionsExt, symlink};
use std::path::Path;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::{Arc, Mutex};

use common::TempDir;
use common::tls::{Authority, Reply, Server};
use ed25519_dalek::{Signature, Verifier, VerifyingKey};
use fleet_agent::http::{Client, Trust};
use fleet_agent::registration::{self, RegisterOptions};
use fleet_agent::{age_identity, encryption, reauth_backoff, token_rotation};
use fleet_protocol::registration::decode_bytes;
use serde_json::{Value, json};

const TOKEN: &str = "agent_flat-1_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA";
const ROTATED: &str = "agent_flat-1_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB";

fn verify(public_key: &str, message: &[u8], signature: &str) {
    let key: [u8; 32] = decode_bytes(public_key).unwrap().try_into().unwrap();
    let signature = Signature::from_slice(&decode_bytes(signature).unwrap()).unwrap();
    VerifyingKey::from_bytes(&key)
        .unwrap()
        .verify(message, &signature)
        .unwrap();
}

/// A fleet that asks to be polled twice before the landlord confirms.
fn fleet(authority: &Authority, public_key: Arc<Mutex<String>>) -> Server {
    let polls = AtomicU32::new(0);
    Server::start(authority.leaf("127.0.0.1", 2040), move |request| {
        let body: Value = serde_json::from_slice(&request.body).unwrap_or(Value::Null);
        match request.target.as_str() {
            "/v1/registration" => {
                *public_key.lock().unwrap() = body["public_key"].as_str().unwrap().to_owned();
                Reply::json(201, r#"{"registration_id":"r1"}"#)
            }
            "/v1/registration/r1/challenge" => {
                if polls.fetch_add(1, Ordering::SeqCst) < 2 {
                    Reply::new(202).header("Retry-After", "7")
                } else {
                    Reply::json(200, r#"{"nonce":"n1","expires_at":"2040-01-01T00:00:00Z"}"#)
                }
            }
            "/v1/registration/r1/token" => {
                verify(
                    &public_key.lock().unwrap(),
                    b"thermoctl-fleet/token/v1\0r1\0n1",
                    body["signature"].as_str().unwrap(),
                );
                Reply::json(200, &json!({"token": TOKEN}).to_string())
            }
            "/v1/apartments/flat-1/token-rotation/challenge" => {
                assert_eq!(
                    request.header("authorization"),
                    Some(format!("Bearer {TOKEN}").as_str())
                );
                Reply::json(200, r#"{"nonce":"n2","expires_at":"2040-01-01T00:00:00Z"}"#)
            }
            "/v1/apartments/flat-1/token-rotation/token" => {
                verify(
                    &public_key.lock().unwrap(),
                    b"thermoctl-fleet/token-rotation/v1\0flat-1\0n2",
                    body["signature"].as_str().unwrap(),
                );
                Reply::json(200, &json!({"token": ROTATED}).to_string())
            }
            _ => Reply::new(404),
        }
    })
}

fn registration_file(dir: &Path, address: &str) -> std::path::PathBuf {
    let path = dir.join("agent-registration.json");
    let content = json!({"fleet_address": address, "registration_code": "CODE-1"});
    std::fs::write(&path, content.to_string()).unwrap();
    path
}

fn mode(path: &Path) -> u32 {
    std::fs::metadata(path).unwrap().permissions().mode() & 0o777
}

#[test]
fn registration_stores_the_token_once_and_rotation_keeps_the_key() {
    let authority = Authority::new();
    let public_key = Arc::new(Mutex::new(String::new()));
    let server = fleet(&authority, public_key.clone());
    let dir = TempDir::new();
    let data = dir.path().join("data");
    let file = registration_file(dir.path(), &server.url());
    let slept = Arc::new(Mutex::new(Vec::new()));
    let record = slept.clone();
    let options = RegisterOptions {
        trust: Trust::Only(authority.pem.clone()),
        sleep: Box::new(move |seconds| record.lock().unwrap().push(seconds)),
        ..RegisterOptions::default()
    };

    let outcome = registration::register(&file, &data, &options).unwrap();
    assert_eq!(
        (outcome.token.as_str(), outcome.already_registered),
        (TOKEN, false)
    );
    assert_eq!(*slept.lock().unwrap(), [7.0, 7.0]);
    for name in ["device_private_key.pem", "agent_token", "age_identity.txt"] {
        assert_eq!(mode(&data.join(name)), 0o600, "{name}");
    }
    assert_eq!(mode(&data), 0o700);
    assert_eq!(mode(&data.join("registration_status")), 0o644);
    assert_eq!(
        std::fs::read_to_string(data.join("registration_status")).unwrap(),
        "status=assigned\n"
    );
    // Only public halves were sent.
    let identity = std::fs::read_to_string(data.join("age_identity.txt")).unwrap();
    let pem = std::fs::read_to_string(data.join("device_private_key.pem")).unwrap();
    assert!(pem.starts_with("-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEI"));
    let secret = pem.lines().nth(1).unwrap();
    for request in server.seen() {
        let body = String::from_utf8_lossy(&request.body).into_owned();
        assert!(!body.contains(identity.trim()) && !body.contains(secret));
    }

    let requests = server.seen().len();
    let again = registration::register(&file, &data, &options).unwrap();
    assert!(again.already_registered);
    assert_eq!(server.seen().len(), requests);

    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    let issued = token_rotation::reauthenticate("flat-1", &data, &client, TOKEN).unwrap();
    assert_eq!(issued, ROTATED);
    assert_eq!(
        registration::load_token(&data).unwrap().as_deref(),
        Some(ROTATED)
    );
    assert_eq!(mode(&data.join("agent_token")), 0o600);
    assert_eq!(
        std::fs::read_to_string(data.join("device_private_key.pem")).unwrap(),
        pem
    );
}

#[test]
fn a_refusal_and_a_poll_limit_end_registration() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2040), |request| {
        match request.target.as_str() {
            "/v1/registration" => Reply::json(201, r#"{"registration_id":"r1"}"#),
            _ => Reply::new(202),
        }
    });
    let dir = TempDir::new();
    let file = registration_file(dir.path(), &server.url());
    let options = RegisterOptions {
        trust: Trust::Only(authority.pem.clone()),
        max_polls: Some(2),
        sleep: Box::new(|_| {}),
        ..RegisterOptions::default()
    };
    let error = registration::register(&file, &dir.path().join("d"), &options).unwrap_err();
    assert!(error.to_string().contains("after 2 poll(s)"), "{error}");
    assert!(
        registration::load_token(&dir.path().join("d"))
            .unwrap()
            .is_none()
    );
}

fn options(authority: &Authority) -> RegisterOptions {
    RegisterOptions {
        trust: Trust::Only(authority.pem.clone()),
        max_polls: Some(1),
        sleep: Box::new(|_| {}),
        ..RegisterOptions::default()
    }
}

fn code_digest() -> String {
    use sha2::{Digest, Sha256};
    Sha256::digest(b"CODE-1")
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

#[test]
fn an_interrupted_wait_resumes_without_spending_the_code_again() {
    let authority = Authority::new();
    let posts = Arc::new(AtomicU32::new(0));
    let confirmed = Arc::new(AtomicU32::new(0));
    let (count, ready) = (posts.clone(), confirmed.clone());
    let server = Server::start(
        authority.leaf("127.0.0.1", 2040),
        move |request| match request.target.as_str() {
            "/v1/registration" if count.fetch_add(1, Ordering::SeqCst) == 0 => {
                Reply::json(201, r#"{"registration_id":"r1"}"#)
            }
            "/v1/registration/r1/challenge" if ready.load(Ordering::SeqCst) == 0 => Reply::new(202),
            "/v1/registration/r1/challenge" => {
                Reply::json(200, r#"{"nonce":"n1","expires_at":"2040-01-01T00:00:00Z"}"#)
            }
            "/v1/registration/r1/token" => Reply::json(200, &json!({"token": TOKEN}).to_string()),
            _ => Reply::new(409),
        },
    );
    let dir = TempDir::new();
    let data = dir.path().join("data");
    let file = registration_file(dir.path(), &server.url());
    let options = options(&authority);

    registration::register(&file, &data, &options).unwrap_err();
    let pending = data.join("registration_pending");
    assert_eq!(
        std::fs::read_to_string(&pending).unwrap(),
        format!(
            r#"{{"registration_id": "r1", "code_sha256": "{}"}}"#,
            code_digest()
        )
    );
    assert_eq!(mode(&pending), 0o600);
    confirmed.store(1, Ordering::SeqCst);
    let outcome = registration::register(&file, &data, &options).unwrap();
    assert_eq!(outcome.token, TOKEN);
    assert_eq!(posts.load(Ordering::SeqCst), 1);
    assert!(!pending.exists());
}

#[test]
fn only_a_pending_entry_for_this_code_is_resumed_and_an_unknown_one_is_dropped() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2040), |request| {
        match request.target.as_str() {
            "/v1/registration" => Reply::json(201, r#"{"registration_id":"new"}"#),
            "/v1/registration/new/challenge" => Reply::new(202),
            _ => Reply::new(404),
        }
    });
    let dir = TempDir::new();
    let file = registration_file(dir.path(), &server.url());
    let options = options(&authority);
    let targets = || -> Vec<String> { server.seen().into_iter().map(|s| s.target).collect() };
    let run = |name: &str, pending: &str| {
        let data = dir.path().join(name);
        std::fs::create_dir(&data).unwrap();
        std::fs::write(data.join("registration_pending"), pending).unwrap();
        let error = registration::register(&file, &data, &options).unwrap_err();
        (error.to_string(), data.join("registration_pending"))
    };

    for (name, pending) in [
        (
            "other",
            r#"{"registration_id": "old", "code_sha256": "00"}"#,
        ),
        ("torn", r#"{"registration_id": "old", "code_"#),
        ("list", r#"["old"]"#),
    ] {
        let (error, path) = run(name, pending);
        assert!(error.contains("Timed out"), "{name}: {error}");
        assert!(std::fs::read_to_string(path).unwrap().contains("\"new\""));
    }
    assert!(!targets().iter().any(|target| target.contains("/old/")));

    let known = json!({"registration_id": "gone", "code_sha256": code_digest()});
    let before = targets().len();
    let (error, path) = run("unknown", &known.to_string());
    assert_eq!(error, "POST .../challenge was refused: 404");
    assert!(!path.exists());
    assert_eq!(targets()[before..], ["/v1/registration/gone/challenge"]);
}

#[test]
fn a_refused_registration_shows_the_status_and_never_the_body() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2040), |request| {
        Reply::json(422, &String::from_utf8_lossy(&request.body))
    });
    let dir = TempDir::new();
    let file = registration_file(dir.path(), &server.url());
    let error = registration::register(&file, &dir.path().join("d"), &options(&authority));
    assert_eq!(
        error.unwrap_err().to_string(),
        "POST /v1/registration was refused: 422"
    );
}

#[test]
fn a_broken_registration_file_is_never_quoted() {
    let dir = TempDir::new();
    let file = dir.path().join("agent-registration.json");
    for content in [
        r#""SECRET-CODE""#,
        r#"{"fleet_address": "https://a.invalid", "registration_code": 31415926}"#,
        r#"{"fleet_address": "", "registration_code": "SECRET-CODE"}"#,
        r#"{"fleet_address": "SECRET-CODE", "registration_code": "c", "fallback_fleet_address": 5}"#,
        r#"{"registration_code": "SECRET-CODE","#,
    ] {
        std::fs::write(&file, content).unwrap();
        let error =
            registration::register(&file, &dir.path().join("d"), &RegisterOptions::default())
                .unwrap_err()
                .to_string();
        assert!(
            !error.contains("SECRET") && !error.contains("31415926"),
            "{error}"
        );
        assert!(error.contains("agent-registration.json"), "{error}");
    }
}

#[test]
fn a_registration_file_from_an_older_card_is_still_read() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2040), |_| Reply::new(500));
    let dir = TempDir::new();
    let file = dir.path().join("agent-registration.json");
    // Fields Python no longer knows are ignored, whatever they hold.
    let content = json!({
        "fleet_address": server.url(),
        "registration_code": "CODE-1",
        "certificate_fingerprint": "no longer read",
        "fallback_certificate_fingerprint": null,
    });
    std::fs::write(&file, content.to_string()).unwrap();
    let error = registration::register(&file, &dir.path().join("d"), &options(&authority));
    assert_eq!(
        error.unwrap_err().to_string(),
        "POST /v1/registration was refused: 500"
    );
}

#[test]
fn a_torn_temporary_file_does_not_block_the_key_or_the_token() {
    let authority = Authority::new();
    let server = fleet(&authority, Arc::new(Mutex::new(String::new())));
    let dir = TempDir::new();
    let data = dir.path().join("data");
    std::fs::create_dir(&data).unwrap();
    for name in ["device_private_key.pem", "agent_token", "age_identity.txt"] {
        let torn = format!("{name}.tmp-{}", std::process::id());
        std::fs::write(data.join(torn), "torn").unwrap();
    }
    let file = registration_file(dir.path(), &server.url());
    let options = RegisterOptions {
        max_polls: None,
        ..options(&authority)
    };
    registration::register(&file, &data, &options).unwrap();
    let mut left: Vec<String> = std::fs::read_dir(&data)
        .unwrap()
        .map(|entry| entry.unwrap().file_name().into_string().unwrap())
        .collect();
    left.sort();
    assert_eq!(
        left,
        [
            "age_identity.txt",
            "agent_token",
            "apartment_id",
            "device_private_key.pem",
            "registration_status"
        ]
    );
}

#[test]
fn a_rotated_token_replaces_the_old_one_in_one_step() {
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2040), |request| {
        if request.target.ends_with("/challenge") {
            Reply::json(200, r#"{"nonce":"n2","expires_at":"2040-01-01T00:00:00Z"}"#)
        } else {
            Reply::json(200, &json!({"token": ROTATED}).to_string())
        }
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    let dir = TempDir::new();
    let data = dir.path();
    let token = data.join("agent_token");
    std::fs::write(&token, TOKEN).unwrap();
    std::fs::set_permissions(&token, PermissionsExt::from_mode(0o600)).unwrap();
    // The write cannot even begin: the old token must still be there.
    let blocker = data.join(format!("agent_token.tmp-{}", std::process::id()));
    std::fs::create_dir(&blocker).unwrap();
    token_rotation::reauthenticate("flat-1", data, &client, TOKEN).unwrap_err();
    assert_eq!(std::fs::read_to_string(&token).unwrap(), TOKEN);
    std::fs::remove_dir(&blocker).unwrap();

    // A planted symlink is removed, never written through.
    std::fs::remove_file(&token).unwrap();
    std::fs::write(data.join("victim"), "untouched").unwrap();
    symlink(data.join("victim"), &token).unwrap();
    token_rotation::reauthenticate("flat-1", data, &client, TOKEN).unwrap();
    assert_eq!(
        std::fs::read_to_string(data.join("victim")).unwrap(),
        "untouched"
    );
    assert_eq!(
        registration::load_token(data).unwrap().as_deref(),
        Some(ROTATED)
    );
}

fn cases(name: &str) -> Vec<Value> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("fixtures")
        .join(name);
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

#[test]
fn registration_files_are_read_like_python() {
    for case in cases("registration_file.json") {
        let text = case["text"].as_str().unwrap();
        let parsed = serde_json::from_str::<fleet_protocol::AgentRegistrationFile>(text).ok();
        let parsed = parsed.map_or(Value::Null, |file| json!(file));
        assert_eq!(parsed, case["parsed"], "{text}");
    }
}

#[test]
fn a_pending_registration_is_resumed_like_python() {
    let dir = TempDir::new();
    let file = dir.path().join("registration_pending");
    for case in cases("pending.json") {
        if let Some(content) = case["content"].as_str() {
            std::fs::write(&file, content).unwrap();
        }
        let digest = case["digest"].as_str().unwrap_or_default();
        let found = registration::load_pending(dir.path(), digest);
        // Deviation: Python turns any JSON value into a string, this agent
        // resumes only from a string, the only thing either agent writes.
        let written: Value = case["content"]
            .as_str()
            .and_then(|content| serde_json::from_str(content).ok())
            .unwrap_or_default();
        let expected = if written["registration_id"].is_string() {
            case["id"].clone()
        } else {
            Value::Null
        };
        assert_eq!(json!(found), expected, "{case}");
    }
}

#[test]
fn an_unsafe_key_or_token_file_is_refused() {
    let dir = TempDir::new();
    let data = dir.path();
    std::fs::write(data.join("agent_token"), "t").unwrap();
    std::fs::set_permissions(data.join("agent_token"), PermissionsExt::from_mode(0o640)).unwrap();
    assert!(registration::load_token(data).is_err());
    std::fs::remove_file(data.join("agent_token")).unwrap();
    symlink(data.join("elsewhere"), data.join("agent_token")).unwrap();
    assert!(registration::load_token(data).is_err());
    symlink(data.join("elsewhere"), data.join("device_private_key.pem")).unwrap();
    assert!(registration::load_or_create_private_key(data).is_err());
    assert!(!data.join("elsewhere").exists());
}

#[test]
fn the_private_key_survives_a_restart() {
    let dir = TempDir::new();
    let first = registration::load_or_create_private_key(dir.path()).unwrap();
    let second = registration::load_or_create_private_key(dir.path()).unwrap();
    assert_eq!(first.to_bytes(), second.to_bytes());
    std::fs::write(dir.path().join("device_private_key.pem"), "not a key").unwrap();
    assert!(registration::load_or_create_private_key(dir.path()).is_err());
}

#[test]
fn backoff_matches_python() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("fixtures/backoff.json");
    let cases: Vec<Value> = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let dir = TempDir::new();
    let file = dir.path().join("reauth_backoff");
    let now = "2026-12-23T10:00:00.250000Z".parse().unwrap();
    for case in cases {
        match case["content"].as_str() {
            Some(content) => std::fs::write(&file, content).unwrap(),
            None => std::fs::remove_file(&file).unwrap(),
        }
        let mut slept = Vec::new();
        let at: jiff::Timestamp = if case["content"].is_null() {
            "2026-12-23T10:00:00Z".parse().unwrap()
        } else {
            now
        };
        reauth_backoff::wait_if_needed(&file, at, &mut |s| slept.push(s));
        reauth_backoff::record_failure(&file, at).unwrap();
        assert_eq!(json!(slept), case["slept"], "{case}");
        assert_eq!(
            std::fs::read_to_string(&file).unwrap(),
            case["written"].as_str().unwrap(),
            "{case}"
        );
    }
    reauth_backoff::record_success(&file).unwrap();
    assert!(!file.exists());
}

#[test]
fn recipients_need_two_different_keys_and_both_can_decrypt() {
    let dir = TempDir::new();
    let identities: Vec<_> = (0..2)
        .map(|n| age_identity::load_or_create_identity(&dir.path().join(n.to_string())).unwrap())
        .collect();
    let keys: Vec<String> = identities.iter().map(age_identity::recipient_for).collect();
    let file = dir.path().join("recipients");
    let load = |content: &str| {
        std::fs::write(&file, content).unwrap();
        encryption::load_recipients(&file)
    };
    assert!(encryption::load_recipients(&dir.path().join("missing")).is_err());
    assert!(load(&format!("{}\n", keys[0])).is_err());
    assert!(load(&format!("{0}\n{0}\n", keys[0])).is_err());
    assert!(load(&format!("{}\n{}\nrubbish\n", keys[0], keys[1])).is_err());
    let pasted = "AGE-SECRET-KEY-1PASTEDBYMISTAKE";
    let error = load(&format!("{}\n{pasted}\n", keys[0])).unwrap_err();
    assert!(!error.to_string().contains("PASTEDBYMISTAKE"));

    let recipients = load(&format!("# x\n\n {} \n{}\n", keys[0], keys[1])).unwrap();
    let mut encrypted = Vec::new();
    encryption::encrypt_stream(&mut &b"content"[..], &mut encrypted, &recipients).unwrap();
    assert!(encrypted.starts_with(b"age-encryption.org/v1\n"));
    for identity in &identities {
        let decryptor = age::Decryptor::new(&encrypted[..]).unwrap();
        let mut plain = Vec::new();
        decryptor
            .decrypt(std::iter::once(identity as &dyn age::Identity))
            .unwrap()
            .read_to_end(&mut plain)
            .unwrap();
        assert_eq!(plain, b"content");
    }
}

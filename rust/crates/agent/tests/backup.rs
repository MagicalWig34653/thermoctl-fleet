//! Ported from `tests/test_agent_backup.py` and `..._diagnostic_bundle.py`.

mod common;

use std::collections::BTreeMap;
use std::io::Read;
use std::path::{Path, PathBuf};

use age::secrecy::ExposeSecret;
use age::x25519::Identity;
use common::TempDir;
use common::docker::{FakeDocker, frames};
use common::tls::{Authority, Reply, Server};
use fleet_agent::backup::{self, BackupConfig, BackupError, UploadError};
use fleet_agent::docker::Docker;
use fleet_agent::http::{Client, Trust};
use fleet_protocol::BackupKind;
use jiff::Timestamp;
use serde_json::Value;

struct Setup {
    directory: TempDir,
    config: BackupConfig,
    keys: [Identity; 2],
}

fn setup() -> Setup {
    let directory = TempDir::new();
    let root = directory.path();
    let database = rusqlite::Connection::open(root.join("thermoctl.db")).unwrap();
    database
        .execute_batch("CREATE TABLE t(v); INSERT INTO t VALUES ('tenant-marker')")
        .unwrap();
    std::fs::create_dir(root.join("z2m")).unwrap();
    std::fs::write(root.join("z2m/database.db"), "device-table-marker").unwrap();
    std::fs::write(root.join("z2m/state.json"), "{\"state\": 1}").unwrap();
    let keys = [Identity::generate(), Identity::generate()];
    let recipients = format!(
        "{}\n# offline\n{}\n",
        keys[0].to_public(),
        keys[1].to_public()
    );
    std::fs::write(root.join("recipients.txt"), recipients).unwrap();
    let config = BackupConfig {
        apartment_id: "flat-1".into(),
        agent_version: "0.1.0-dev".into(),
        staging_dir: root.join("staging"),
        thermoctl_db_path: root.join("thermoctl.db"),
        zigbee2mqtt_dir: root.join("z2m"),
        recipients_file: root.join("recipients.txt"),
        watchdog_state_path: Some(root.join("watchdog.env")),
    };
    Setup {
        directory,
        config,
        keys,
    }
}

fn staged(config: &BackupConfig) -> Vec<PathBuf> {
    std::fs::read_dir(&config.staging_dir)
        .map(|entries| entries.map(|entry| entry.unwrap().path()).collect())
        .unwrap_or_default()
}

fn decrypt(path: &Path, key: &Identity) -> Vec<u8> {
    let decryptor = age::Decryptor::new(std::fs::File::open(path).unwrap()).unwrap();
    let mut reader = decryptor
        .decrypt(std::iter::once(key as &dyn age::Identity))
        .unwrap();
    let mut plain = Vec::new();
    reader.read_to_end(&mut plain).unwrap();
    plain
}

fn members(tar: &[u8]) -> BTreeMap<String, Vec<u8>> {
    tar::Archive::new(tar)
        .entries()
        .unwrap()
        .map(|entry| {
            let mut entry = entry.unwrap();
            let name = entry.path().unwrap().display().to_string();
            let mut content = Vec::new();
            entry.read_to_end(&mut content).unwrap();
            (name, content)
        })
        .collect()
}

fn now() -> Timestamp {
    "2026-12-23T10:00:00Z".parse().unwrap()
}

#[test]
fn operational_data_is_encrypted_to_both_keys_and_nothing_plain_remains() {
    use std::os::unix::fs::PermissionsExt;
    let setup = setup();
    let artifact = backup::create_backup(true, &setup.config, now(), None).unwrap();
    assert_eq!(artifact.kind, BackupKind::OperationalData);
    assert_eq!(staged(&setup.config), std::slice::from_ref(&artifact.path));
    let mode = std::fs::metadata(&artifact.path)
        .unwrap()
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);
    let sealed = std::fs::read(&artifact.path).unwrap();
    assert!(sealed.starts_with(b"age-encryption.org/v1\n"));
    assert!(!String::from_utf8_lossy(&sealed).contains("marker"));
    assert_eq!(artifact.size_bytes, sealed.len() as u64);
    assert_eq!(artifact.content_hash.len(), 64);
    for key in &setup.keys {
        let found = members(&decrypt(&artifact.path, key));
        assert_eq!(
            found.keys().collect::<Vec<_>>(),
            ["thermoctl/thermoctl.db", "zigbee2mqtt/database.db"]
        );
        assert_eq!(found["zigbee2mqtt/database.db"], b"device-table-marker");
        assert!(found["thermoctl/thermoctl.db"].starts_with(b"SQLite format 3\0"));
    }
}

#[test]
fn without_two_keys_no_tenant_byte_is_copied() {
    let setup = setup();
    let one = setup.keys[0].to_public().to_string();
    for content in [None, Some(one.clone()), Some(format!("{one}\n{one}\n"))] {
        match content {
            None => std::fs::remove_file(&setup.config.recipients_file).unwrap(),
            Some(content) => std::fs::write(&setup.config.recipients_file, content).unwrap(),
        }
        let refused = backup::create_backup(true, &setup.config, now(), None);
        assert!(matches!(refused, Err(BackupError::Recipients(_))));
        assert!(staged(&setup.config).is_empty());
    }
    let secret = setup.keys[0].to_string();
    std::fs::write(&setup.config.recipients_file, secret.expose_secret()).unwrap();
    let Err(error) = backup::create_backup(true, &setup.config, now(), None) else {
        panic!("a secret key was accepted");
    };
    assert!(!error.to_string().contains("AGE-SECRET-KEY"));
}

#[test]
fn a_failing_snapshot_leaves_nothing_behind() {
    let setup = setup();
    std::fs::write(&setup.config.thermoctl_db_path, "not a database at all").unwrap();
    assert!(backup::create_backup(true, &setup.config, now(), None).is_err());
    assert!(staged(&setup.config).is_empty());
    std::fs::remove_file(&setup.config.thermoctl_db_path).unwrap();
    assert!(backup::create_backup(true, &setup.config, now(), None).is_err());
    assert!(!setup.config.thermoctl_db_path.exists());
    assert!(staged(&setup.config).is_empty());
}

#[test]
fn the_device_configuration_carries_no_tenant_data() {
    let setup = setup();
    let artifact = backup::create_backup(false, &setup.config, now(), None).unwrap();
    let text = std::fs::read_to_string(&artifact.path).unwrap();
    assert_eq!(
        text,
        "{\"agent_version\": \"0.1.0-dev\", \"apartment_id\": \"flat-1\", \
         \"created_at\": \"2026-12-23T10:00:00+00:00\"}"
    );
}

#[test]
fn an_upload_names_kind_and_hash_and_the_stage_is_emptied() {
    let setup = setup();
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), |seen| {
        if seen.target.contains("kind=device_config") {
            Reply::json(
                201,
                r#"{"id":"b1","kind":"device_config","received_at":"2026-12-23T10:00:00Z","size_bytes":1,"content_hash":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}"#,
            )
        } else {
            Reply::new(503)
        }
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    let watchdog = setup.directory.path().join("watchdog.env");
    std::fs::write(&watchdog, "desired=d1\nproven=p1\n").unwrap();
    let accepted = backup::create_and_upload(&client, &setup.config, false, now()).unwrap();
    let sent = String::from_utf8_lossy(&server.seen()[0].body).into_owned();
    assert!(sent.contains("\"agent_proven_digest\": \"p1\""), "{sent}");
    assert_eq!(accepted.content_hash.len(), 64);
    let failed = backup::create_and_upload(&client, &setup.config, true, now());
    assert!(matches!(
        failed,
        Err(backup::CycleError::Upload(UploadError::Http(_)))
    ));
    assert!(staged(&setup.config).is_empty());
    let seen = server.seen();
    let prefix = "/v1/backups?kind=device_config&content_hash=";
    assert!(seen[0].target.starts_with(prefix), "{}", seen[0].target);
    assert_eq!(
        seen[0].header("content-type"),
        Some("application/octet-stream")
    );
    assert!(
        seen[1]
            .target
            .starts_with("/v1/backups?kind=operational_data&content_hash=")
    );
    assert!(seen[1].body.starts_with(b"age-encryption.org/v1\n"));
}

#[test]
fn the_diagnostic_bundle_is_encrypted_and_notes_what_is_missing() {
    let setup = setup();
    let docker = FakeDocker::start(|seen| {
        let path = seen.target.split('?').next().unwrap();
        match path {
            "/containers/thermoctl/logs" => Reply {
                status: 200,
                headers: Vec::new(),
                body: frames(&["decided something\n"]),
            },
            "/containers/thermoctl/json" | "/containers/thermoctl-agent/json" => {
                Reply::json(200, r#"{"State":{"Status":"running"},"Image":"i"}"#)
            }
            _ => Reply::new(404),
        }
    });
    let engine = Docker::new(&docker.socket()).unwrap();
    let watchdog = setup.directory.path().join("state.env");
    std::fs::write(&watchdog, "desired=d\nproven=p\n").unwrap();
    let artifact =
        backup::create_diagnostic_bundle(&setup.config, now(), Some(&watchdog), &engine).unwrap();
    assert_eq!(staged(&setup.config), std::slice::from_ref(&artifact.path));
    let found = members(&decrypt(&artifact.path, &setup.keys[1]));
    assert_eq!(
        found.keys().collect::<Vec<_>>(),
        [
            "manifest.json",
            "services/agent.log",
            "services/mosquitto.log",
            "services/thermoctl.log",
            "services/zigbee2mqtt.log",
            "zigbee/state.json",
        ]
    );
    assert_eq!(found["services/thermoctl.log"], b"decided something\n");
    assert!(found["services/agent.log"].starts_with(b"log unavailable for 'thermoctl-agent': "));
    let manifest: Value = serde_json::from_slice(&found["manifest.json"]).unwrap();
    assert_eq!(manifest["apartment_id"], "flat-1");
    assert_eq!(manifest["window_hours"], 6.0);
    assert_eq!(manifest["agent_digest"], "d");
    assert_eq!(manifest["agent_proven_digest"], "p");
    assert_eq!(manifest["services"]["thermoctl"]["lines"], 1);
    assert_eq!(manifest["services"]["thermoctl"]["truncated"], false);
    assert_eq!(
        manifest["services"]["thermoctl"]["state"]["status"],
        "running"
    );
    assert_eq!(manifest["services"]["agent"]["available"], false);
    assert_eq!(manifest["services"]["agent"]["state"]["status"], "running");
    assert!(manifest["services"]["mosquitto"]["state_error"].is_string());
    assert_eq!(manifest["zigbee_state"]["included"], true);
    assert_eq!(manifest["control_decisions"]["available"], false);
    // Like Python: `null` where there is no /proc (a development machine).
    if Path::new("/proc/meminfo").exists() {
        assert!(manifest["memory"]["MemTotal"].is_u64());
    } else {
        assert!(manifest["memory"].is_null());
    }
    assert!(manifest["disk"]["total_bytes"].is_u64());
    let first = docker.seen()[0].target.clone();
    assert!(first.ends_with(&format!("since={}", now().as_second() - 6 * 3600)));
}

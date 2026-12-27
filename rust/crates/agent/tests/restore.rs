//! Ported from `tests/test_agent_restore.py`.

mod common;

use std::io::Write;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicU16, Ordering};

use age::secrecy::ExposeSecret;
use age::x25519::{Identity, Recipient};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use common::TempDir;
use common::tls::{Authority, Reply, Server};
use fleet_agent::age_identity::load_or_create_identity;
use fleet_agent::http::{Client, Trust};
use fleet_agent::restore::{self, RestoreTargets};
use fleet_protocol::PendingRestore;
use serde_json::{Value, json};

fn targets(root: &Path) -> RestoreTargets {
    std::fs::create_dir_all(root.join("live/db")).unwrap();
    std::fs::create_dir_all(root.join("live/z2m")).unwrap();
    std::fs::create_dir_all(root.join("data")).unwrap();
    RestoreTargets {
        data_dir: root.join("data"),
        thermoctl_db_path: root.join("live/db/thermoctl.db"),
        zigbee2mqtt_dir: root.join("live/z2m"),
        staging_dir: root.join("data/pending-restore"),
        mover_status_path: root.join("status.json"),
    }
}

fn seal(plain: &[u8], to: &Recipient, armored: bool) -> String {
    let encryptor =
        age::Encryptor::with_recipients(std::iter::once(to as &dyn age::Recipient)).unwrap();
    let format = if armored {
        age::armor::Format::AsciiArmor
    } else {
        age::armor::Format::Binary
    };
    let mut out = Vec::new();
    let armor = age::armor::ArmoredWriter::wrap_output(&mut out, format).unwrap();
    let mut writer = encryptor.wrap_output(armor).unwrap();
    writer.write_all(plain).unwrap();
    writer.finish().unwrap().finish().unwrap();
    STANDARD.encode(out)
}

fn archive(members: &[(&str, &str)]) -> Vec<u8> {
    let mut builder = tar::Builder::new(Vec::new());
    for (name, content) in members {
        let mut header = tar::Header::new_gnu();
        header.set_size(content.len() as u64);
        header.set_mode(0o600);
        builder
            .append_data(&mut header, name, content.as_bytes())
            .unwrap();
    }
    builder.into_inner().unwrap()
}

fn pending(targets: &RestoreTargets, tar: &[u8], armored: bool) -> PendingRestore {
    let device = load_or_create_identity(&targets.data_dir).unwrap();
    let landlord = Identity::generate();
    let key = format!("{}\n", landlord.to_string().expose_secret());
    PendingRestore {
        key_block_b64: seal(key.as_bytes(), &device.to_public(), armored),
        operational_backup_id: "backup-7".into(),
        operational_data_b64: seal(tar, &landlord.to_public(), false),
        device_config_backup_id: Some("cfg-1".into()),
        device_config_b64: Some(STANDARD.encode("{\"a\": 1}")),
    }
}

const FULL: [(&str, &str); 3] = [
    ("thermoctl/thermoctl.db", "db"),
    ("zigbee2mqtt/database.db", "devices"),
    ("zigbee2mqtt/coordinator_backup.json", "{}"),
];

fn files(root: &Path) -> Vec<String> {
    let mut found = Vec::new();
    let mut open = vec![root.to_path_buf()];
    while let Some(directory) = open.pop() {
        for entry in std::fs::read_dir(directory).into_iter().flatten() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                open.push(path);
            } else {
                found.push(path.strip_prefix(root).unwrap().display().to_string());
            }
        }
    }
    found.sort();
    found
}

fn detail(pending: &PendingRestore, targets: &RestoreTargets) -> (bool, String) {
    let result = restore::apply_pending_restore(pending, targets).unwrap();
    (result.success, result.detail)
}

#[test]
fn a_restore_is_staged_privately_with_the_manifest_the_mover_reads() {
    use std::os::unix::fs::PermissionsExt;
    let directory = TempDir::new();
    let targets = targets(directory.path());
    let pending = pending(&targets, &archive(&FULL), true);
    assert_eq!(
        detail(&pending, &targets),
        (true, "staged, awaiting apply".into())
    );
    assert_eq!(
        files(&targets.staging_dir),
        [
            "manifest.json",
            "thermoctl.db",
            "zigbee2mqtt/coordinator_backup.json",
            "zigbee2mqtt/database.db",
        ]
    );
    for name in files(&targets.staging_dir) {
        let path = targets.staging_dir.join(name);
        let mode = std::fs::metadata(path).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
    }
    let text = std::fs::read_to_string(targets.staging_dir.join("manifest.json")).unwrap();
    assert!(
        text.starts_with(
            "{\"backup_id\": \"backup-7\", \"files\": [{\"path\": \"thermoctl.db\", \"sha256\": "
        ),
        "{text}"
    );
    let manifest: Value = serde_json::from_str(&text).unwrap();
    assert_eq!(manifest["files"][0]["size_bytes"], 2);
    assert_eq!(
        std::fs::read_to_string(targets.data_dir.join("device_config.json")).unwrap(),
        "{\"a\": 1}"
    );
    assert!(!targets.thermoctl_db_path.exists());

    assert_eq!(
        detail(&pending, &targets),
        (
            false,
            "a staged restore already exists, awaiting the mover".into()
        )
    );
}

#[test]
fn a_store_that_holds_data_is_left_alone() {
    let directory = TempDir::new();
    let targets = targets(directory.path());
    let pending = pending(&targets, &archive(&FULL), false);
    let coordinator = targets.zigbee2mqtt_dir.join("coordinator_backup.json");
    let database = targets.zigbee2mqtt_dir.join("database.db");
    for occupied in [&targets.thermoctl_db_path, &database, &coordinator] {
        std::fs::write(occupied, "x").unwrap();
        assert_eq!(
            detail(&pending, &targets),
            (false, "operational data store is not empty".into())
        );
        assert!(files(&targets.staging_dir).is_empty());
        std::fs::remove_file(occupied).unwrap();
    }
    std::fs::write(&targets.thermoctl_db_path, "").unwrap();
    assert!(detail(&pending, &targets).0);
}

#[test]
fn an_unsafe_staging_directory_gets_nothing() {
    let directory = TempDir::new();
    let root = directory.path();
    let base = targets(root);
    let pending = pending(&base, &archive(&FULL), false);
    let refused = (
        false,
        String::from("staging directory is unsafe (symlink or overlaps live data)"),
    );
    let with = |staging: std::path::PathBuf| {
        let mut targets = base.clone();
        targets.staging_dir = staging;
        detail(&pending, &targets)
    };
    assert_eq!(with(root.join("live/z2m")), refused);
    assert_eq!(with(root.join("live/db/new")), refused);
    assert_eq!(with(root.join("live")), refused);
    assert_eq!(with(root.join("data/missing/../../live/z2m/in")), refused);
    let link = root.join("link");
    std::os::unix::fs::symlink(root.join("live/z2m"), &link).unwrap();
    assert_eq!(with(link.clone()), refused);
    assert_eq!(with(link.join("deeper")), refused);
    std::fs::create_dir_all(root.join("planted")).unwrap();
    std::os::unix::fs::symlink(root.join("live/z2m"), root.join("planted/zigbee2mqtt")).unwrap();
    assert_eq!(with(root.join("planted")), refused);
    assert!(files(&root.join("live")).is_empty());
    assert!(
        std::fs::read_dir(root.join("live/z2m"))
            .unwrap()
            .next()
            .is_none()
    );

    // A link higher up that leads nowhere near live data is no problem.
    std::os::unix::fs::symlink(root.join("data"), root.join("alias")).unwrap();
    assert!(with(root.join("alias/x/../staged")).0);
}

#[test]
fn a_wrong_key_or_a_broken_archive_stages_nothing() {
    let directory = TempDir::new();
    let targets = targets(directory.path());
    let good = pending(&targets, &archive(&FULL), false);
    let other = Identity::generate().to_public();
    for broken in [
        PendingRestore {
            key_block_b64: seal(b"x", &other, false),
            ..good.clone()
        },
        PendingRestore {
            key_block_b64: "%%%".into(),
            ..good.clone()
        },
        PendingRestore {
            operational_data_b64: seal(b"x", &other, false),
            ..good.clone()
        },
    ] {
        assert_eq!(
            detail(&broken, &targets),
            (
                false,
                "key block or operational data could not be decrypted".into()
            )
        );
    }
    for tar in [b"not a tar".repeat(100), archive(&FULL[1..])] {
        assert_eq!(
            detail(&pending(&targets, &tar, false), &targets),
            (false, "decrypted archive is missing expected files".into())
        );
    }
    assert!(files(&targets.staging_dir).is_empty());
}

#[test]
fn a_symlink_inside_the_archive_stages_nothing() {
    let directory = TempDir::new();
    let targets = targets(directory.path());
    for (at, (linked, _)) in FULL.iter().enumerate() {
        let mut builder = tar::Builder::new(Vec::new());
        for (index, (name, content)) in FULL.iter().enumerate() {
            let mut header = tar::Header::new_gnu();
            header.set_mode(0o600);
            if index == at {
                header.set_entry_type(tar::EntryType::Symlink);
                header.set_size(0);
                builder
                    .append_link(&mut header, name, "/etc/hostname")
                    .unwrap();
            } else {
                header.set_size(content.len() as u64);
                builder
                    .append_data(&mut header, name, content.as_bytes())
                    .unwrap();
            }
        }
        let tar = builder.into_inner().unwrap();
        assert_eq!(
            detail(&pending(&targets, &tar, false), &targets),
            (false, "decrypted archive is missing expected files".into()),
            "{linked}"
        );
        assert!(files(&targets.staging_dir).is_empty());
    }
}

#[test]
fn the_mover_outcome_is_forwarded_once_and_retried_until_accepted() {
    let directory = TempDir::new();
    let targets = targets(directory.path());
    let authority = Authority::new();
    let status = Arc::new(AtomicU16::new(503));
    let current = status.clone();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), move |seen| {
        match seen.target.as_str() {
            "/v1/restore" => Reply::new(204),
            _ => Reply::new(current.load(Ordering::Relaxed)),
        }
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    let results = || -> Vec<Value> {
        server
            .seen()
            .into_iter()
            .filter(|seen| seen.target == "/v1/restore/result")
            .map(|seen| serde_json::from_slice(&seen.body).unwrap())
            .collect()
    };
    let run = || restore::poll_once(&client, &targets);

    run().unwrap();
    assert!(results().is_empty());
    assert_eq!(server.seen()[0].target, "/v1/device/age-recipient");
    std::fs::write(&targets.mover_status_path, "{").unwrap();
    run().unwrap();
    std::fs::write(
        &targets.mover_status_path,
        r#"{"backup_id":"b1","result":"failure","detail":"file too large"}"#,
    )
    .unwrap();
    run().unwrap();
    status.store(204, Ordering::Relaxed);
    run().unwrap();
    run().unwrap();
    let sent = results();
    assert_eq!(sent.len(), 2);
    assert_eq!(
        sent[1],
        json!({"success": false, "detail": "file too large"})
    );
    let marker = targets.data_dir.join("mover_status_reported_backup_id");
    assert_eq!(std::fs::read_to_string(marker).unwrap(), "b1");
}

#[test]
fn a_pending_restore_is_fetched_staged_and_reported() {
    let directory = TempDir::new();
    let targets = targets(directory.path());
    let body = serde_json::to_string(&pending(&targets, &archive(&FULL), false)).unwrap();
    let authority = Authority::new();
    let server = Server::start(authority.leaf("127.0.0.1", 2099), move |seen| {
        match seen.target.as_str() {
            "/v1/restore" => Reply::json(200, &body),
            _ => Reply::new(204),
        }
    });
    let client = Client::new(&server.url(), Trust::Only(authority.pem.clone())).unwrap();
    restore::poll_once(&client, &targets).unwrap();
    let report = server.seen().pop().unwrap();
    assert_eq!(report.target, "/v1/restore/result");
    let report: Value = serde_json::from_slice(&report.body).unwrap();
    assert_eq!(
        report,
        json!({"success": true, "detail": "staged, awaiting apply"})
    );
}

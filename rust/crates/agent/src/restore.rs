//! Device side of a restore (`agent/restore.py`): fetch, decrypt, stage. The
//! live data directories are only ever read; moving the staged files there is
//! the restore mover's job, with its own checks.

use std::fs::{self, DirBuilder};
use std::io::{self, Read};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

use age::armor::ArmoredReader;
use age::x25519::Identity;
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use fleet_protocol::{AgeRecipientReport, PendingRestore, RestoreResult};
use jiff::Timestamp;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::age_identity::{load_or_create_identity, recipient_for};
use crate::http::{Client, Request};
use crate::pytext;
use crate::safe_io::{read_text_safe, write_bytes_safe};
use crate::sync::Event;

pub const DEFAULT_POLL_INTERVAL_S: f64 = 60.0;
const MANIFEST_FILENAME: &str = "manifest.json";
/// The mover's `DetailPartialMove`.
const MOVER_PARTIAL: &str = "move failed partway; remaining files left staged";
const REPORTED_MARKER: &str = "mover_status_reported_backup_id";

// The only texts ever reported: none of them can carry decrypted content.
const STAGED: &str = "staged, awaiting apply";
const STORE_NOT_EMPTY: &str = "operational data store is not empty";
const ALREADY_STAGED: &str = "a staged restore already exists, awaiting the mover";
const DECRYPT_FAILED: &str = "key block or operational data could not be decrypted";
const MALFORMED_ARCHIVE: &str = "decrypted archive is missing expected files";
const UNSAFE_STAGING: &str = "staging directory is unsafe (symlink or overlaps live data)";
const WRITE_FAILED: &str = "staged files could not be written";

#[derive(Debug, Clone)]
pub struct RestoreTargets {
    pub data_dir: PathBuf,
    /// Live and read-only for this process.
    pub thermoctl_db_path: PathBuf,
    pub zigbee2mqtt_dir: PathBuf,
    pub staging_dir: PathBuf,
    pub mover_status_path: PathBuf,
}

fn text(error: impl std::fmt::Display) -> String {
    error.to_string()
}

fn result(success: bool, detail: &str) -> RestoreResult {
    RestoreResult {
        success,
        detail: detail.to_owned(),
    }
}

/// Removes `.` and `..` by name alone; only used where nothing can be a link.
fn normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other),
        }
    }
    out
}

/// Where `path` will really be once its missing components exist.
fn resolve_prospective(path: &Path) -> io::Result<PathBuf> {
    if path.exists() {
        return path.canonicalize();
    }
    let components: Vec<Component> = path.components().collect();
    for count in (0..components.len()).rev() {
        let prefix: PathBuf = components[..count].iter().collect();
        let prefix = if count == 0 {
            PathBuf::from(".")
        } else {
            prefix
        };
        if prefix.exists() {
            let missing: PathBuf = components[count..].iter().collect();
            return Ok(normalize(&prefix.canonicalize()?.join(missing)));
        }
    }
    Err(io::Error::other("no existing part of the path"))
}

/// Creates `path` as a private directory, after checking that it is no link and
/// does not lie in, or around, live data. `Ok(false)`: unsafe.
fn create_safe_directory(path: &Path, live: &[PathBuf]) -> io::Result<bool> {
    if fs::symlink_metadata(path).is_ok_and(|found| !found.is_dir()) {
        return Ok(false);
    }
    let expected = resolve_prospective(path)?;
    if live
        .iter()
        .any(|boundary| expected.starts_with(boundary) || boundary.starts_with(&expected))
    {
        return Ok(false);
    }
    if let Some(parent) = path.parent().filter(|p| !p.as_os_str().is_empty()) {
        fs::create_dir_all(parent)?;
    }
    match DirBuilder::new().mode(0o700).create(path) {
        Err(error) if !(error.kind() == io::ErrorKind::AlreadyExists && path.is_dir()) => {
            return Err(error);
        }
        _ => {}
    }
    Ok(fs::symlink_metadata(path)?.is_dir() && path.canonicalize()? == expected)
}

fn staging_is_safe(targets: &RestoreTargets) -> io::Result<bool> {
    let database_directory = targets
        .thermoctl_db_path
        .parent()
        .unwrap_or_else(|| Path::new("."));
    let live = [
        resolve_prospective(database_directory)?,
        resolve_prospective(&targets.zigbee2mqtt_dir)?,
    ];
    Ok(create_safe_directory(&targets.staging_dir, &live)?
        && create_safe_directory(&targets.staging_dir.join("zigbee2mqtt"), &live)?)
}

/// Advisory only: the mover checks again before it moves anything.
fn store_is_empty(targets: &RestoreTargets) -> bool {
    !fs::metadata(&targets.thermoctl_db_path).is_ok_and(|found| found.len() > 0)
        && !targets.zigbee2mqtt_dir.join("database.db").exists()
        && !targets
            .zigbee2mqtt_dir
            .join("coordinator_backup.json")
            .exists()
}

fn base64_decode(text: &str) -> Option<Vec<u8>> {
    let compact: String = text.chars().filter(|c| !c.is_ascii_whitespace()).collect();
    STANDARD.decode(compact).ok()
}

/// Binary or armored age, as `pyrage` takes both.
fn open(ciphertext: &[u8], identity: &Identity) -> Option<Vec<u8>> {
    let decryptor = age::Decryptor::new_buffered(ArmoredReader::new(ciphertext)).ok()?;
    let mut reader = decryptor
        .decrypt(std::iter::once(identity as &dyn age::Identity))
        .ok()?;
    let mut plain = Vec::new();
    reader.read_to_end(&mut plain).ok()?;
    Some(plain)
}

fn decrypt(pending: &PendingRestore, device: &Identity) -> Option<Vec<u8>> {
    let mut key = open(&base64_decode(&pending.key_block_b64)?, device)?;
    let landlord = std::str::from_utf8(&key)
        .ok()
        .filter(|key| key.is_ascii())
        .and_then(|key| pytext::strip(key).parse::<Identity>().ok());
    key.fill(0);
    open(&base64_decode(&pending.operational_data_b64)?, &landlord?)
}

/// The expected members, all in memory; `None` for a malformed archive.
fn unpack(tar: &[u8]) -> Option<Vec<(&'static str, Vec<u8>)>> {
    const MEMBERS: [(&str, &str); 3] = [
        ("thermoctl/thermoctl.db", "thermoctl.db"),
        ("zigbee2mqtt/database.db", "zigbee2mqtt/database.db"),
        (
            "zigbee2mqtt/coordinator_backup.json",
            "zigbee2mqtt/coordinator_backup.json",
        ),
    ];
    let mut found: [Option<Vec<u8>>; 3] = [None, None, None];
    for entry in tar::Archive::new(tar).entries().ok()? {
        let mut entry = entry.ok()?;
        let name = entry.path_bytes().into_owned();
        let Some(at) = MEMBERS
            .iter()
            .position(|(member, _)| member.as_bytes() == name)
        else {
            continue;
        };
        if !entry.header().entry_type().is_file() {
            return None;
        }
        let mut content = Vec::new();
        entry.read_to_end(&mut content).ok()?;
        if content.len() as u64 != entry.size() {
            return None;
        }
        found[at] = Some(content);
    }
    found[0].as_ref()?;
    Some(
        MEMBERS
            .iter()
            .zip(found)
            .filter_map(|((_, staged), content)| Some((*staged, content?)))
            .collect(),
    )
}

/// Removes what a restore stages, the manifest first: the mover acts on its presence.
fn discard_staged_files(targets: &RestoreTargets) -> io::Result<()> {
    for name in [
        MANIFEST_FILENAME,
        "thermoctl.db",
        "zigbee2mqtt/database.db",
        "zigbee2mqtt/coordinator_backup.json",
    ] {
        match fs::remove_file(targets.staging_dir.join(name)) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
            _ => {}
        }
    }
    Ok(())
}

/// Whether the mover has refused exactly the restore that is staged now.
/// A partial move stays: the mover can still finish it.
fn mover_rejected_staged(targets: &RestoreTargets) -> Result<bool, String> {
    let Some((run_id, status)) = read_mover_status(targets)? else {
        return Ok(false);
    };
    if status.success || status.detail == MOVER_PARTIAL {
        return Ok(false);
    }
    // An older verdict on the same backup says nothing about this staging.
    let judged = || {
        let (backup_id, timestamp) = run_id.rsplit_once('@')?;
        let path = targets.staging_dir.join(MANIFEST_FILENAME);
        let manifest: Value = serde_json::from_str(&fs::read_to_string(&path).ok()?).ok()?;
        let written = fs::metadata(&path).ok()?.modified().ok()?;
        let written = written
            .duration_since(std::time::UNIX_EPOCH)
            .ok()?
            .as_secs();
        Some(
            manifest.get("backup_id")?.as_str()? == backup_id
                && timestamp.parse::<u64>().ok()? >= written,
        )
    };
    Ok(judged().unwrap_or(false))
}

/// Written last: the mover takes its presence as "the restore is complete".
fn write_manifest(
    targets: &RestoreTargets,
    backup_id: &str,
    files: &[(&str, Vec<u8>)],
) -> Result<(), String> {
    let files: Vec<Value> = files
        .iter()
        .map(|(path, content)| {
            let sha256: String = Sha256::digest(content)
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            json!({"path": path, "size_bytes": content.len(), "sha256": sha256})
        })
        .collect();
    let manifest = json!({
        "backup_id": backup_id,
        "staged_at": pytext::isoformat(Timestamp::now()),
        "files": files,
    });
    let manifest = pytext::json_dumps_ascii(&manifest).map_err(text)?;
    let path = targets.staging_dir.join(MANIFEST_FILENAME);
    write_bytes_safe(&path, manifest.as_bytes(), 0o600).map_err(text)
}

/// Stages one restore. A refusal is a result; `Err` is a local failure.
pub fn apply_pending_restore(
    pending: &PendingRestore,
    targets: &RestoreTargets,
) -> Result<RestoreResult, String> {
    if !staging_is_safe(targets).map_err(text)? {
        warning!(
            "Restore staging directory is unsafe (symlink or overlaps live data) -- nothing \
             decrypted, nothing staged."
        );
        return Ok(result(false, UNSAFE_STAGING));
    }
    // Before any outcome of this restore, refusals included: a status left by an
    // earlier run must not be reported as its result.
    let mark_earlier_run = || -> Result<(), String> {
        if let Some((run_id, _)) = read_mover_status(targets)? {
            let marker = targets.data_dir.join(REPORTED_MARKER);
            write_bytes_safe(&marker, run_id.as_bytes(), 0o600).map_err(text)?;
        }
        Ok(())
    };
    if let Err(error) = mark_earlier_run() {
        warning!("Restore files could not be written -- nothing staged: {error}");
        return Ok(result(false, WRITE_FAILED));
    }
    if !store_is_empty(targets) {
        return Ok(result(false, STORE_NOT_EMPTY));
    }
    if targets.staging_dir.join(MANIFEST_FILENAME).is_file() && !mover_rejected_staged(targets)? {
        return Ok(result(false, ALREADY_STAGED));
    }

    let device = load_or_create_identity(&targets.data_dir).map_err(text)?;
    let Some(mut tar) = decrypt(pending, &device) else {
        warning!(
            "Restore key block or operational data could not be decrypted (wrong/corrupt key or \
             data) -- nothing staged."
        );
        return Ok(result(false, DECRYPT_FAILED));
    };
    let unpacked = unpack(&tar);
    tar.fill(0);
    let Some(files) = unpacked else {
        warning!("Decrypted operational-data archive is malformed -- nothing staged.");
        return Ok(result(false, MALFORMED_ARCHIVE));
    };

    let stage = || {
        // Whatever is still here was refused or never got a manifest.
        discard_staged_files(targets).map_err(text)?;
        for (path, content) in &files {
            write_bytes_safe(&targets.staging_dir.join(path), content, 0o600).map_err(text)?;
        }
        // The mover refuses any entry the manifest does not list.
        if !files
            .iter()
            .any(|(path, _)| path.starts_with("zigbee2mqtt/"))
        {
            fs::remove_dir(targets.staging_dir.join("zigbee2mqtt")).map_err(text)?;
        }
        write_manifest(targets, &pending.operational_backup_id, &files)
    };
    if let Err(error) = stage() {
        warning!("Restore files could not be written -- nothing staged: {error}");
        return Ok(result(false, WRITE_FAILED));
    }

    if let Some(encoded) = &pending.device_config_b64 {
        let content = base64_decode(encoded).ok_or("device configuration is not base64")?;
        let path = targets.data_dir.join("device_config.json");
        write_bytes_safe(&path, &content, 0o600).map_err(text)?;
    }
    Ok(result(true, STAGED))
}

fn post<T: serde::Serialize>(client: &Client, target: &str, body: &T) -> Result<(), String> {
    let body = serde_json::to_string(body).map_err(text)?;
    let response = client
        .send(Request::post(target).json(body))
        .map_err(text)?;
    if (200..300).contains(&response.status) {
        Ok(())
    } else {
        Err(format!("{target} was refused: {}", response.status))
    }
}

/// Reports the public recipient of this device; fleet takes the same value
/// any number of times.
pub fn ensure_age_recipient_reported(client: &Client, data_dir: &Path) {
    let report = || {
        let identity = load_or_create_identity(data_dir).map_err(text)?;
        let report = AgeRecipientReport {
            recipient: recipient_for(&identity),
        };
        post(client, "/v1/device/age-recipient", &report)
    };
    if let Err(error) = report() {
        warning!("Reporting the age recipient to the fleet failed; will retry later: {error}");
    }
}

fn report_result(client: &Client, result: &RestoreResult) -> bool {
    post(client, "/v1/restore/result", result)
        .inspect_err(|error| {
            warning!("Reporting the restore result to the fleet failed: {error}");
        })
        .is_ok()
}

fn fetch(client: &Client) -> Result<Option<PendingRestore>, String> {
    let response = client.send(Request::get("/v1/restore")).map_err(text)?;
    match response.status {
        204 => Ok(None),
        200..300 => serde_json::from_slice(&response.body)
            .map(Some)
            .map_err(|_| "unexpected answer to GET /v1/restore".into()),
        status => Err(format!("GET /v1/restore was refused: {status}")),
    }
}

/// One mover run: its id (backup id plus the mover's timestamp, so restoring
/// the same backup again is a new run) and its outcome.
fn read_mover_status(targets: &RestoreTargets) -> Result<Option<(String, RestoreResult)>, String> {
    let Some(raw) = read_text_safe(&targets.mover_status_path).map_err(text)? else {
        return Ok(None);
    };
    let parsed = || {
        let payload: Value = serde_json::from_str(&raw).ok()?;
        let success = match payload.get("result")?.as_str()? {
            "success" => true,
            "failure" => false,
            _ => return None,
        };
        let backup_id = payload.get("backup_id")?.as_str()?.to_owned();
        let detail = payload.get("detail")?.as_str()?;
        let run_id = match payload.get("timestamp").filter(|value| !value.is_null()) {
            _ if backup_id.is_empty() => String::new(),
            Some(timestamp) => format!("{backup_id}@{timestamp}"),
            None => backup_id,
        };
        Some((run_id, result(success, detail)))
    };
    let Some(status) = parsed() else {
        warning!("Restore-mover status file is malformed -- ignoring.");
        return Ok(None);
    };
    Ok(Some(status).filter(|(run_id, _)| !run_id.is_empty()))
}

/// Forwards what the mover wrote, once; kept for a retry until fleet took it.
fn forward_mover_status(client: &Client, targets: &RestoreTargets) -> Result<(), String> {
    let Some((run_id, outcome)) = read_mover_status(targets)? else {
        return Ok(());
    };
    let marker = targets.data_dir.join(REPORTED_MARKER);
    if read_text_safe(&marker).map_err(text)?.as_ref() == Some(&run_id) {
        return Ok(());
    }
    if report_result(client, &outcome) {
        write_bytes_safe(&marker, run_id.as_bytes(), 0o600).map_err(text)?;
    }
    Ok(())
}

/// One full round.
pub fn poll_once(client: &Client, targets: &RestoreTargets) -> Result<(), String> {
    ensure_age_recipient_reported(client, &targets.data_dir);
    if let Some(pending) = fetch(client)? {
        let outcome = apply_pending_restore(&pending, targets)?;
        report_result(client, &outcome);
    }
    forward_mover_status(client, targets)
}

pub fn run_poll_loop(client: &Client, targets: &RestoreTargets, interval: Duration, stop: &Event) {
    while !stop.is_set() {
        if let Err(error) = poll_once(client, targets) {
            warning!("Restore poll iteration failed: {error}");
        }
        stop.wait(interval);
    }
}

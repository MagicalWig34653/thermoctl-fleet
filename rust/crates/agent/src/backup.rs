//! Backups and the diagnostic bundle (the `create_backup` and
//! `create_diagnostic_bundle` parts of `agent/loop.py`). Operational data and
//! bundles only ever leave the staging directory age-encrypted.

use std::fmt;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;

use fleet_protocol::{BackupKind, BackupUploadAccepted, DiagnosticBundleUploadAccepted};
use jiff::Timestamp;
use rusqlite::backup::{Backup, StepResult};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::docker::Docker;
use crate::encryption::{encrypt_stream, load_recipients};
use crate::http::{Body, Client, Request, Response};
use crate::sync::{AgentLock, Event};
use crate::thermoctl_reader::{read_disk_usage, read_memory_usage};
use crate::{pytext, state};

pub const DAILY_INTERVAL: Duration = Duration::from_secs(86_400);
/// The service names of the desired state, as the Python agent reads them.
/// Name in the bundle and name of the container.
const BUNDLE_CONTAINERS: [(&str, &str); 4] = [
    ("thermoctl", "thermoctl"),
    ("zigbee2mqtt", "zigbee2mqtt"),
    ("mosquitto", "mosquitto"),
    ("agent", "thermoctl-agent"),
];
/// A snapshot, not a channel: not configurable.
const BUNDLE_WINDOW_HOURS: i64 = 6;
const BUNDLE_MAX_LINES: usize = 2000;
const BUNDLE_MAX_BYTES: usize = 2_000_000;
const BUNDLE_MAX_ZIGBEE_STATE: u64 = 500_000;
const BUNDLE_MAX_TOTAL: u64 = 20_000_000;

#[derive(Debug, Clone)]
pub struct BackupConfig {
    pub apartment_id: String,
    pub agent_version: String,
    pub staging_dir: PathBuf,
    pub thermoctl_db_path: PathBuf,
    pub zigbee2mqtt_dir: PathBuf,
    pub recipients_file: PathBuf,
    pub watchdog_state_path: Option<PathBuf>,
}

#[derive(Debug)]
pub enum BackupError {
    /// No usable recipients: nothing was read, nothing written.
    Recipients(String),
    Failed(String),
}

impl fmt::Display for BackupError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Self::Recipients(text) | Self::Failed(text)) = self;
        formatter.write_str(text)
    }
}

impl std::error::Error for BackupError {}

fn failed(error: impl fmt::Display) -> BackupError {
    BackupError::Failed(error.to_string())
}

#[derive(Debug)]
pub enum UploadError {
    /// Not reached, or refused.
    Http(String),
    /// Accepted with an answer that is not the expected one.
    Invalid(String),
}

impl fmt::Display for UploadError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Self::Http(text) | Self::Invalid(text)) = self;
        formatter.write_str(text)
    }
}

impl std::error::Error for UploadError {}

#[derive(Debug)]
pub enum CycleError {
    Create(BackupError),
    Upload(UploadError),
}

impl fmt::Display for CycleError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Create(error) => error.fmt(formatter),
            Self::Upload(error) => error.fmt(formatter),
        }
    }
}

impl std::error::Error for CycleError {}

/// A file or directory that goes away with this value, also on every error.
#[derive(Debug)]
struct Scratch(PathBuf);

impl Drop for Scratch {
    fn drop(&mut self) {
        if fs::symlink_metadata(&self.0).is_ok_and(|found| found.is_dir()) {
            let _ = fs::remove_dir_all(&self.0);
        } else {
            let _ = fs::remove_file(&self.0);
        }
    }
}

fn unique(directory: &Path, prefix: &str, suffix: &str) -> io::Result<PathBuf> {
    let random = getrandom::u64().map_err(|error| io::Error::other(error.to_string()))?;
    Ok(directory.join(format!("{prefix}{random:016x}{suffix}")))
}

/// A new private file.
fn scratch_file(directory: &Path, prefix: &str, suffix: &str) -> io::Result<(Scratch, File)> {
    let path = unique(directory, prefix, suffix)?;
    let file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)?;
    Ok((Scratch(path), file))
}

fn private_file(path: &Path, content: &[u8]) -> io::Result<()> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)?
        .write_all(content)
}

/// One staged file, ready to upload and removed when dropped. For operational
/// data it is the encrypted one; there is no plaintext variant of this value.
#[derive(Debug)]
pub struct Artifact {
    pub kind: BackupKind,
    pub path: PathBuf,
    pub content_hash: String,
    pub size_bytes: u64,
    _scratch: Scratch,
}

fn artifact(kind: BackupKind, scratch: Scratch) -> io::Result<Artifact> {
    let mut file = File::open(&scratch.0)?;
    let mut digest = Sha256::new();
    let mut size_bytes = 0;
    let mut chunk = vec![0; 64 * 1024];
    loop {
        let read = file.read(&mut chunk)?;
        if read == 0 {
            break;
        }
        digest.update(&chunk[..read]);
        size_bytes += read as u64;
    }
    Ok(Artifact {
        kind,
        path: scratch.0.clone(),
        content_hash: digest
            .finalize()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect(),
        size_bytes,
        _scratch: scratch,
    })
}

/// A consistent copy by SQLite's online backup, also while thermoctl writes.
/// The source is opened read-only.
fn snapshot_database(source: &Path, destination: &Path) -> Result<(), rusqlite::Error> {
    let source = Connection::open_with_flags(source, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut destination = Connection::open(destination)?;
    let backup = Backup::new(&source, &mut destination)?;
    while backup.step(-1)? != StepResult::Done {
        std::thread::sleep(Duration::from_millis(250));
    }
    Ok(())
}

fn seal(
    plain: &Path,
    recipients: &[age::x25519::Recipient],
    staging: &Path,
    prefix: &str,
) -> Result<Scratch, BackupError> {
    let (sealed, mut destination) = scratch_file(staging, prefix, ".age").map_err(failed)?;
    let mut source = File::open(plain).map_err(failed)?;
    encrypt_stream(&mut source, &mut destination, recipients).map_err(failed)?;
    destination.flush().map_err(failed)?;
    Ok(sealed)
}

/// Creates one backup in the staging directory.
pub fn create_backup(
    operational_data: bool,
    config: &BackupConfig,
    now: Timestamp,
    watchdog_state_path: Option<&Path>,
) -> Result<Artifact, BackupError> {
    let staging = &config.staging_dir;
    fs::create_dir_all(staging).map_err(failed)?;

    if !operational_data {
        let payload = state::device_config_snapshot(
            &config.apartment_id,
            &config.agent_version,
            now,
            watchdog_state_path,
        );
        let (scratch, mut file) =
            scratch_file(staging, "device-config-", ".json").map_err(failed)?;
        file.write_all(&payload).map_err(failed)?;
        return artifact(BackupKind::DeviceConfig, scratch).map_err(failed);
    }

    // Before any tenant data is touched.
    let recipients = load_recipients(&config.recipients_file)
        .map_err(|error| BackupError::Recipients(error.to_string()))?;

    let (snapshot, _) = scratch_file(staging, "thermoctl-db-", ".sqlite3").map_err(failed)?;
    let (tar, file) = scratch_file(staging, "operational-data-", ".tar").map_err(failed)?;
    snapshot_database(&config.thermoctl_db_path, &snapshot.0).map_err(failed)?;

    let mut builder = tar::Builder::new(file);
    builder.follow_symlinks(false);
    builder
        .append_path_with_name(&snapshot.0, "thermoctl/thermoctl.db")
        .map_err(failed)?;
    for name in ["database.db", "coordinator_backup.json"] {
        let path = config.zigbee2mqtt_dir.join(name);
        if path.is_file() {
            builder
                .append_path_with_name(&path, format!("zigbee2mqtt/{name}"))
                .map_err(failed)?;
        }
    }
    builder
        .into_inner()
        .and_then(|mut file| file.flush())
        .map_err(failed)?;

    let sealed = seal(&tar.0, &recipients, staging, "operational-data-")?;
    artifact(BackupKind::OperationalData, sealed).map_err(failed)
}

fn upload(client: &Client, target: &str, path: &Path) -> Result<Response, UploadError> {
    let request = Request::post(target)
        .header("Content-Type", "application/octet-stream")
        .body(Body::File(path.to_path_buf()));
    let response = client
        .send(request)
        .map_err(|error| UploadError::Http(error.to_string()))?;
    if !(200..300).contains(&response.status) {
        return Err(UploadError::Http(format!(
            "POST was refused: {}",
            response.status
        )));
    }
    Ok(response)
}

fn answer<T: serde::de::DeserializeOwned>(response: &Response) -> Result<T, UploadError> {
    serde_json::from_slice(&response.body)
        .map_err(|_| UploadError::Invalid("unexpected answer to an upload".into()))
}

pub fn upload_backup(
    client: &Client,
    artifact: &Artifact,
) -> Result<BackupUploadAccepted, UploadError> {
    let kind = match artifact.kind {
        BackupKind::DeviceConfig => "device_config",
        BackupKind::OperationalData => "operational_data",
    };
    let target = format!(
        "/v1/backups?kind={kind}&content_hash={}",
        artifact.content_hash
    );
    answer(&upload(client, &target, &artifact.path)?)
}

/// `create_backup` and `upload_backup`.
pub fn create_and_upload(
    client: &Client,
    config: &BackupConfig,
    operational_data: bool,
    now: Timestamp,
) -> Result<BackupUploadAccepted, CycleError> {
    let watchdog = config.watchdog_state_path.as_deref();
    let artifact =
        create_backup(operational_data, config, now, watchdog).map_err(CycleError::Create)?;
    upload_backup(client, &artifact).map_err(CycleError::Upload)
}

/// Both kinds once a day, the first time at once.
pub fn run_daily_scheduler(
    client: &Client,
    config: &BackupConfig,
    stop: &Event,
    agent_lock: &AgentLock,
) {
    while !stop.is_set() {
        let now = Timestamp::now();
        for operational_data in [false, true] {
            let _guard = agent_lock.lock();
            if let Err(error) = create_and_upload(client, config, operational_data, now) {
                warning!(
                    "Scheduled daily backup failed (operational_data={operational_data}): {error}"
                );
            }
        }
        stop.wait(DAILY_INTERVAL);
    }
}

/// Zigbee2MQTT's own state file, if there is one of reasonable size.
fn zigbee_state(directory: &Path) -> (Option<String>, String) {
    let path = directory.join("state.json");
    let read = || -> io::Result<Vec<u8>> {
        // A FIFO would block the agent for good.
        if !fs::metadata(&path)?.is_file() {
            return Err(io::Error::other("not a regular file"));
        }
        let mut raw = Vec::new();
        File::open(&path)?
            .take(BUNDLE_MAX_ZIGBEE_STATE + 1)
            .read_to_end(&mut raw)?;
        Ok(raw)
    };
    match read() {
        Err(error) => (None, format!("state.json not readable ({error}).")),
        Ok(raw) if raw.len() as u64 > BUNDLE_MAX_ZIGBEE_STATE => (
            None,
            format!("state.json exceeds {BUNDLE_MAX_ZIGBEE_STATE} bytes, skipped."),
        ),
        Ok(raw) => (
            Some(String::from_utf8_lossy(&raw).into_owned()),
            "ok".into(),
        ),
    }
}

/// Logs and states of the four services over the last hours, encrypted like
/// the operational data. One service that cannot be read is noted, not fatal.
pub fn create_diagnostic_bundle(
    config: &BackupConfig,
    now: Timestamp,
    watchdog_state_path: Option<&Path>,
    docker: &Docker,
) -> Result<Artifact, BackupError> {
    let staging = &config.staging_dir;
    fs::create_dir_all(staging).map_err(failed)?;
    // Before any content is touched.
    let recipients = load_recipients(&config.recipients_file)
        .map_err(|error| BackupError::Recipients(error.to_string()))?;
    let since = now.as_second() - BUNDLE_WINDOW_HOURS * 3600;

    let directory = Scratch(unique(staging, "diagnostic-bundle-", "").map_err(failed)?);
    DirBuilder::new()
        .mode(0o700)
        .create(&directory.0)
        .map_err(failed)?;
    let (tar, file) = scratch_file(staging, "diagnostic-bundle-", ".tar").map_err(failed)?;
    let mut builder = tar::Builder::new(file);
    let mut add = |file_name: &str, content: &[u8], name: &str| -> Result<(), BackupError> {
        let path = directory.0.join(file_name);
        private_file(&path, content).map_err(failed)?;
        builder.append_path_with_name(&path, name).map_err(failed)
    };

    let mut services = Map::new();
    for (name, container) in BUNDLE_CONTAINERS {
        let window = docker.log_window(container, since, BUNDLE_MAX_LINES, BUNDLE_MAX_BYTES);
        let (content, mut entry) = match window {
            Ok((lines, truncated)) => (
                lines.iter().map(|line| format!("{line}\n")).collect(),
                json!({"available": true, "lines": lines.len(), "truncated": truncated}),
            ),
            Err(error) => (
                format!("log unavailable for '{container}': {error}\n"),
                json!({"available": false, "error": error.to_string()}),
            ),
        };
        match docker.container_state(container) {
            Ok(found) => entry["state"] = found,
            Err(error) => entry["state_error"] = error.to_string().into(),
        }
        add(
            &format!("{name}.log"),
            content.as_bytes(),
            &format!("services/{name}.log"),
        )?;
        services.insert(name.into(), entry);
    }

    let (content, note) = zigbee_state(&config.zigbee2mqtt_dir);
    let included = content.is_some();
    if let Some(content) = content {
        add("zigbee-state.json", content.as_bytes(), "zigbee/state.json")?;
    }

    let disk = read_disk_usage(Path::new("/")).map(|disk| {
        json!({"total_bytes": disk.total_bytes, "used_bytes": disk.used_bytes,
               "free_bytes": disk.free_bytes})
    });
    let mut manifest = json!({
        "apartment_id": config.apartment_id,
        "agent_version": config.agent_version,
        "created_at": pytext::isoformat(now),
        "window_hours": BUNDLE_WINDOW_HOURS as f64,
        "services": services,
        "memory": read_memory_usage(Path::new("/proc/meminfo")),
        "disk": disk,
        "zigbee_state": {"note": note, "included": included},
        "control_decisions": {
            "available": false,
            "note": "No dedicated thermoctl endpoint exposes control decisions locally yet \
                     (see docs/specification.md section 21.5, P5.3b scope) -- see \
                     services/thermoctl.log in this same bundle for what that container's \
                     own log records within the same time window instead.",
        },
    });
    if let Some((desired, proven)) = watchdog_state_path.and_then(state::read_watchdog_state) {
        manifest["agent_digest"] = Value::from(desired);
        manifest["agent_proven_digest"] = Value::from(proven);
    }
    let manifest = pytext::json_dumps(&manifest).map_err(failed)?;
    add("manifest.json", manifest.as_bytes(), "manifest.json")?;
    builder
        .into_inner()
        .and_then(|mut file| file.flush())
        .map_err(failed)?;

    let size = fs::metadata(&tar.0).map_err(failed)?.len();
    if size > BUNDLE_MAX_TOTAL {
        return Err(BackupError::Failed(format!(
            "diagnostic bundle exceeds {BUNDLE_MAX_TOTAL} bytes ({size} bytes) before \
             encryption -- refusing to encrypt and upload an unexpectedly large bundle."
        )));
    }
    let sealed = seal(&tar.0, &recipients, staging, "diagnostic-bundle-")?;
    artifact(BackupKind::OperationalData, sealed).map_err(failed)
}

pub fn upload_diagnostic_bundle(
    client: &Client,
    command_id: &str,
    artifact: &Artifact,
) -> Result<DiagnosticBundleUploadAccepted, UploadError> {
    let target = format!(
        "/v1/commands/{command_id}/bundle?content_hash={}",
        artifact.content_hash
    );
    answer(&upload(client, &target, &artifact.path)?)
}

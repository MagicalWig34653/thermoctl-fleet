//! What the agent keeps on disk about commands, the watchdog, the LEDs and the
//! desired state (the file parts of `agent/loop.py`). Every format here is read
//! again by the Python agent, the watchdog or the LED program.

use std::fs;
use std::io;
use std::path::Path;

use fleet_protocol::DesiredStateEvent;
use jiff::Timestamp;
use serde::Serialize;
use serde_json::{Value, json};

use crate::pytext;
use crate::safe_io::{StateError, append_bytes_safe, read_text_safe, write_bytes_safe};
use crate::sources::digest_is_well_formed;

pub const MAX_EXECUTED_IDS: usize = 200;
pub const LOCAL_LOG_MAX_BYTES: usize = 1_000_000;
/// The order in which one differing service is picked; the agent comes last.
pub const RECONCILE_SERVICE_ORDER: [&str; 4] = ["thermoctl", "mosquitto", "zigbee2mqtt", "agent"];
/// The agent never recreates its own container, so no swap record names it.
const PENDING_SWAP_SERVICES: [&str; 3] = ["thermoctl", "zigbee2mqtt", "mosquitto"];
const PROVEN_ADVANCE_AFTER_S: f64 = 3600.0;

/// The only place a container name comes from, never a file or the cloud.
pub fn container_name(service: &str) -> Option<&'static str> {
    match service {
        "thermoctl" => Some("thermoctl"),
        "zigbee2mqtt" => Some("zigbee2mqtt"),
        "mosquitto" => Some("mosquitto"),
        "agent" => Some("thermoctl-agent"),
        _ => None,
    }
}

fn parent_directory(path: &Path) -> io::Result<()> {
    match path.parent() {
        Some(parent) if !parent.as_os_str().is_empty() => fs::create_dir_all(parent),
        _ => Ok(()),
    }
}

fn write(path: &Path, content: &[u8], mode: u32) -> Result<(), StateError> {
    parent_directory(path)?;
    write_bytes_safe(path, content, mode)
}

fn remove(path: &Path) -> Result<(), StateError> {
    match fs::remove_file(path) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error.into()),
        _ => Ok(()),
    }
}

/// An id that may be written into the line-based file and into a URL.
pub fn is_valid_command_id(id: &str) -> bool {
    (1..=128).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

/// Fails closed: an unusable file must not read as "nothing executed yet".
pub fn load_executed_ids(path: &Path) -> Result<Vec<String>, StateError> {
    let text = read_text_safe(path)?.unwrap_or_default();
    let mut ids: Vec<String> = pytext::splitlines(&text)
        .into_iter()
        .filter(|line| !line.is_empty())
        .map(str::to_owned)
        .collect();
    ids.drain(..ids.len().saturating_sub(MAX_EXECUTED_IDS));
    Ok(ids)
}

pub fn record_executed(ids: &mut Vec<String>, id: &str, path: &Path) -> Result<(), StateError> {
    ids.push(id.to_owned());
    ids.drain(..ids.len().saturating_sub(MAX_EXECUTED_IDS));
    let text: String = ids.iter().map(|id| format!("{id}\n")).collect();
    write(path, text.as_bytes(), 0o600)
}

/// One line in the apartment's own log. The message may hold text from the
/// cloud, so it cannot start a line of its own. Failing to write is not an
/// error: nothing depends on this file.
pub fn append_local_log(path: &Path, message: &str, max_bytes: usize) {
    info!("{message}");
    let escaped = message
        .replace('\\', "\\\\")
        .replace('\n', "\\n")
        .replace('\r', "\\r");
    let mut line = format!("{} {escaped}", pytext::isoformat(Timestamp::now()));
    line.truncate(line.floor_char_boundary(max_bytes.saturating_sub(1)));
    line.push('\n');

    if parent_directory(path).is_err() {
        return;
    }
    if fs::metadata(path).is_ok_and(|found| found.len() >= max_bytes as u64) {
        let mut backup = path.as_os_str().to_owned();
        backup.push(".1");
        if fs::rename(path, backup).is_err() {
            return;
        }
    }
    // A link or a special file is refused; that is not worth a message.
    let _ = append_bytes_safe(path, line.as_bytes());
}

/// `desired`, `proven` and `since` of the watchdog's state file. `None` unless
/// both digests are there: a file without them is an anomaly, not a fresh start.
pub fn read_watchdog_state_full(path: &Path) -> Option<(String, String, i64)> {
    let text = fs::read_to_string(path).ok()?;
    let (mut desired, mut proven, mut since) = (None, None, 0);
    for line in pytext::splitlines(&text) {
        let (key, value) = line.split_once('=').unwrap_or((line, ""));
        match key {
            "desired" => desired = Some(value),
            "proven" => proven = Some(value),
            "since" => since = pytext::integer(value).unwrap_or(0),
            _ => {}
        }
    }
    let present = |value: Option<&str>| value.filter(|v| !v.is_empty()).map(str::to_owned);
    Some((present(desired)?, present(proven)?, since))
}

pub fn read_watchdog_state(path: &Path) -> Option<(String, String)> {
    read_watchdog_state_full(path).map(|(desired, proven, _)| (desired, proven))
}

/// The hand-over to the watchdog. `since` is set anew on every write.
pub fn report_watchdog_state(
    path: &Path,
    desired: &str,
    proven: Option<&str>,
) -> Result<(), StateError> {
    let proven = proven.map_or(String::new(), |proven| format!("proven={proven}\n"));
    let since = Timestamp::now().as_second();
    let content = format!("desired={desired}\n{proven}since={since}\n");
    write_bytes_safe(path, content.as_bytes(), 0o644)
}

pub fn report_health(path: &Path, digest: &str, version: &str) -> Result<(), StateError> {
    let now = Timestamp::now().as_second();
    let content = format!("timestamp={now}\ndigest={digest}\nversion={version}\n");
    write_bytes_safe(path, content.as_bytes(), 0o644)
}

/// The agent does not know about faults or the control loop yet, so the file is
/// deliberately stale: the LED program treats that as "unknown", never as fine.
pub fn report_led_status(path: &Path, cloud_contact: bool) -> Result<(), StateError> {
    let contact = if cloud_contact { "ok" } else { "lost" };
    let content = format!("timestamp=0\ncloud_contact={contact}\nfault=unknown\ncontrol=unknown\n");
    write(path, content.as_bytes(), 0o644)
}

/// After an hour, and only while this process runs `desired` itself, the agent
/// makes it the rollback target.
pub fn maybe_advance_proven(
    path: &Path,
    now: Timestamp,
    own_digest: Option<&str>,
) -> Result<bool, StateError> {
    let Some((desired, proven, since)) = read_watchdog_state_full(path) else {
        return Ok(false);
    };
    let elapsed = now.as_microsecond() as f64 / 1e6 - since as f64;
    if desired == proven
        || since <= 0
        || elapsed < PROVEN_ADVANCE_AFTER_S
        || own_digest != Some(desired.as_str())
    {
        return Ok(false);
    }
    report_watchdog_state(path, &desired, Some(&desired))?;
    Ok(true)
}

/// Anything unreadable or invalid means that nothing is held, so that a damaged
/// file is never acted upon.
pub fn load_held_desired_state(path: &Path) -> Option<DesiredStateEvent> {
    let raw = read_text_safe(path).ok()??;
    let raw = pytext::strip(&raw);
    if raw.is_empty() {
        return None;
    }
    let held = serde_json::from_str(raw).ok();
    if held.is_none() {
        warning!("Held desired-state file is invalid; treating as unset.");
    }
    held
}

pub fn save_held_desired_state(path: &Path, event: &DesiredStateEvent) -> Result<(), StateError> {
    let text = serde_json::to_string(event)
        .map_err(|error| StateError::Unsafe(format!("desired state: {error}")))?;
    write(path, text.as_bytes(), 0o600)
}

fn text_field(data: &Value, key: &str) -> Option<String> {
    data.get(key)?.as_str().map(str::to_owned)
}

/// A digest rolled back as unhealthy for one revision.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct FailedRollback {
    pub revision: u64,
    pub service: String,
    pub digest: String,
}

/// This record only ever suppresses a retry, so a damaged one is no record.
pub fn load_failed_rollback(path: &Path) -> Option<FailedRollback> {
    let raw = read_text_safe(path).ok()??;
    let data: Value = serde_json::from_str(pytext::strip(&raw)).ok()?;
    let record = FailedRollback {
        revision: data.get("revision")?.as_u64()?,
        service: text_field(&data, "service")?,
        digest: text_field(&data, "digest")?,
    };
    (RECONCILE_SERVICE_ORDER.contains(&record.service.as_str())
        && digest_is_well_formed(&record.digest))
    .then_some(record)
}

fn save_record<T: Serialize>(path: &Path, record: Option<&T>) -> Result<(), StateError> {
    let Some(record) = record else {
        return remove(path);
    };
    let text = pytext::json_dumps(record)
        .map_err(|error| StateError::Unsafe(format!("record: {error}")))?;
    write(path, text.as_bytes(), 0o600)
}

pub fn save_failed_rollback(
    path: &Path,
    record: Option<&FailedRollback>,
) -> Result<(), StateError> {
    save_record(path, record)
}

/// A swap still waiting for its health deadline. It names no container and no
/// repository on purpose: those never come from a file.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct PendingSwap {
    pub service: String,
    pub previous_digest: String,
    pub new_digest: String,
    pub since: f64,
}

/// Fails closed: a damaged record must not read as "nothing pending", or a
/// failing revision would never be rolled back.
pub fn load_pending_swap(path: &Path) -> Result<Option<PendingSwap>, StateError> {
    let Some(raw) = read_text_safe(path)? else {
        return Ok(None);
    };
    let parse = || {
        let data: Value = serde_json::from_str(&raw).ok()?;
        let swap = PendingSwap {
            service: text_field(&data, "service")?,
            previous_digest: text_field(&data, "previous_digest")?,
            new_digest: text_field(&data, "new_digest")?,
            since: data.get("since")?.as_f64()?,
        };
        (PENDING_SWAP_SERVICES.contains(&swap.service.as_str())
            && digest_is_well_formed(&swap.previous_digest)
            && digest_is_well_formed(&swap.new_digest))
        .then_some(swap)
    };
    parse().map(Some).ok_or_else(|| {
        StateError::Unsafe(format!("{}: invalid pending swap record", path.display()))
    })
}

pub fn save_pending_swap(path: &Path, swap: Option<&PendingSwap>) -> Result<(), StateError> {
    save_record(path, swap)
}

/// The content of the device configuration backup: no tenant data.
pub fn device_config_snapshot(
    apartment_id: &str,
    agent_version: &str,
    now: Timestamp,
    watchdog_state_path: Option<&Path>,
) -> Vec<u8> {
    let mut payload = json!({
        "apartment_id": apartment_id,
        "agent_version": agent_version,
        "created_at": pytext::isoformat(now),
    });
    if let Some((desired, proven)) = watchdog_state_path.and_then(read_watchdog_state) {
        payload["agent_digest"] = desired.into();
        payload["agent_proven_digest"] = proven.into();
    }
    // A `Value` serializes its keys sorted.
    pytext::json_dumps(&payload)
        .unwrap_or_default()
        .into_bytes()
}

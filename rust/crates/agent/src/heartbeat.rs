//! Collecting, sending and buffering heartbeats (`agent.loop.collect_heartbeat`,
//! `agent/heartbeat_sender.py`, `agent/heartbeat_reporter.py`).

use std::fmt;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use fleet_protocol::heartbeat::{FleetPathReport, MAX_CATCH_UP_HEARTBEATS};
use fleet_protocol::{DateTime, Heartbeat, PROTOCOL_VERSION};
use jiff::Timestamp;

use crate::http::{Client, Request, Response};
use crate::pytext;
use crate::safe_io::{StateError, write_bytes_safe};
use crate::storage_wear::read_storage_report;
use crate::sync::lock;
use crate::thermoctl_reader::{read_system_state, read_thermoctl};

pub const HEARTBEAT_BUFFER_FILENAME: &str = "heartbeat-buffer.json";

#[derive(Debug)]
pub enum HeartbeatError {
    /// 401/403: retrying with the same token never helps, so nothing is
    /// buffered.
    Auth(String),
    /// Asked to send another apartment's heartbeat; refused before any call.
    ApartmentMismatch(String),
    /// The heartbeat or the buffer could not be written.
    State(String),
}

impl fmt::Display for HeartbeatError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Self::Auth(text) | Self::ApartmentMismatch(text) | Self::State(text)) = self;
        formatter.write_str(text)
    }
}

impl std::error::Error for HeartbeatError {}

impl From<StateError> for HeartbeatError {
    fn from(error: StateError) -> Self {
        Self::State(error.to_string())
    }
}

fn encode<T: serde::Serialize + ?Sized>(value: &T) -> Result<String, HeartbeatError> {
    serde_json::to_string(value).map_err(|error| HeartbeatError::State(error.to_string()))
}

fn load_buffer(path: &Path) -> Result<Vec<Heartbeat>, HeartbeatError> {
    if !path.exists() {
        return Ok(Vec::new());
    }
    let raw = fs::read_to_string(path)
        .map_err(|error| HeartbeatError::State(format!("{}: {error}", path.display())))?;
    let raw = pytext::strip(&raw);
    if raw.is_empty() {
        return Ok(Vec::new());
    }
    Ok(serde_json::from_str(raw).unwrap_or_else(|_| {
        // A damaged buffer must not stop every later heartbeat.
        warning!(
            "Heartbeat buffer {} is unreadable; discarding it.",
            path.display()
        );
        Vec::new()
    }))
}

fn save_buffer(path: &Path, heartbeats: &[Heartbeat]) -> Result<(), HeartbeatError> {
    let text = encode(heartbeats)?;
    write_bytes_safe(path, text.as_bytes(), 0o600)?;
    Ok(())
}

fn append(path: &Path, heartbeat: &Heartbeat) -> Result<(), HeartbeatError> {
    let mut buffer = load_buffer(path)?;
    buffer.push(heartbeat.clone());
    let excess = buffer.len().saturating_sub(MAX_CATCH_UP_HEARTBEATS);
    save_buffer(path, &buffer[excess..])
}

fn refuse_auth(target: &str, response: &Response) -> Result<(), HeartbeatError> {
    if matches!(response.status, 401 | 403) {
        return Err(HeartbeatError::Auth(format!(
            "POST {target} was refused: {} {}",
            response.status,
            response.text()
        )));
    }
    Ok(())
}

fn flush(client: &Client, path: &Path, apartment: &str) -> Result<(), HeartbeatError> {
    let mut buffer = load_buffer(path)?;
    let stored = buffer.len();
    // Left over from an earlier registration of this device: never sendable.
    buffer.retain(|entry| entry.apartment == apartment);
    if buffer.len() != stored {
        save_buffer(path, &buffer)?;
    }
    if buffer.is_empty() {
        return Ok(());
    }
    let count = buffer.len();
    let request = Request::post("/v1/heartbeats").json(encode(&buffer)?);
    let response = match client.send(request) {
        Ok(response) => response,
        Err(error) => {
            warning!("Flushing {count} buffered heartbeat(s) failed ({error}); keeping buffer.");
            return Ok(());
        }
    };
    refuse_auth("/v1/heartbeats", &response)?;
    if response.status != 204 {
        let status = response.status;
        warning!("Flushing {count} buffered heartbeat(s) failed ({status}); keeping buffer.");
        return Ok(());
    }
    save_buffer(path, &[])?;
    info!("Flushed {count} buffered heartbeat(s).");
    Ok(())
}

/// Sends what is buffered, then `heartbeat`; buffers it on failure. `true`
/// only if fleet accepted it.
pub fn send_heartbeat(
    client: &Client,
    heartbeat: &Heartbeat,
    apartment: &str,
    buffer_path: &Path,
) -> Result<bool, HeartbeatError> {
    if heartbeat.apartment != apartment {
        return Err(HeartbeatError::ApartmentMismatch(format!(
            "refusing to send a heartbeat for apartment '{}' using the token for '{apartment}'.",
            heartbeat.apartment
        )));
    }
    flush(client, buffer_path, apartment)?;

    let request = Request::post("/v1/heartbeat").json(encode(heartbeat)?);
    match client.send(request) {
        Ok(response) => {
            refuse_auth("/v1/heartbeat", &response)?;
            if response.status == 204 {
                return Ok(true);
            }
            warning!("Sending heartbeat failed ({}); buffering.", response.status);
        }
        Err(error) => warning!("Sending heartbeat failed ({error}); buffering."),
    }
    append(buffer_path, heartbeat)?;
    Ok(false)
}

/// Local clock minus fleet's, from the `Date` header of `/healthz`, which has
/// whole seconds, hence the half second. `None` while fleet is unreachable.
pub fn measure_clock_drift(client: &Client) -> Option<f64> {
    let before = Timestamp::now();
    let response = client.send(Request::get("/healthz")).ok()?;
    let header = response.header("Date")?;
    // "-0000" means "offset unknown".
    if header.trim_end().ends_with("-0000") {
        return None;
    }
    let server = jiff::fmt::rfc2822::parse(header).ok()?.timestamp();
    let middle = before
        .as_microsecond()
        .midpoint(Timestamp::now().as_microsecond());
    let drift = (middle - server.as_microsecond()) as f64 / 1e6 - 0.5;
    format!("{drift:.1}").parse().ok()
}

pub struct ReporterSettings {
    pub client: Client,
    pub apartment: String,
    pub agent_version: String,
    pub thermoctl_url: String,
    pub thermoctl_token_file: PathBuf,
    pub buffer_path: PathBuf,
    pub sys_root: PathBuf,
    pub proc_root: PathBuf,
    pub data_path: PathBuf,
    pub fleet_path: Box<dyn Fn() -> Option<FleetPathReport> + Send + Sync>,
}

/// Used by the periodic loop and by `report_now`; the lock keeps the two from
/// writing the buffer at the same time.
pub struct HeartbeatReporter {
    settings: ReporterSettings,
    lock: Mutex<()>,
}

impl HeartbeatReporter {
    pub fn new(settings: ReporterSettings) -> Self {
        Self {
            settings,
            lock: Mutex::new(()),
        }
    }

    /// `true` if fleet accepted the heartbeat, `false` if it was buffered.
    pub fn report(&self) -> Result<bool, HeartbeatError> {
        let _guard = lock(&self.lock);
        let s = &self.settings;
        let thermoctl = read_thermoctl(&s.thermoctl_url, &s.thermoctl_token_file);
        let drift = measure_clock_drift(&s.client);
        let system = read_system_state(&s.proc_root, &s.data_path, drift);
        let now = Timestamp::now();
        let heartbeat = Heartbeat {
            apartment: s.apartment.clone(),
            sent_at: DateTime::utc(now)
                .ok_or_else(|| HeartbeatError::State("the clock is out of range".into()))?,
            agent: s.agent_version.clone(),
            protocol_version: PROTOCOL_VERSION,
            thermoctl: thermoctl.thermoctl,
            control: thermoctl.control,
            devices: thermoctl.devices,
            system,
            open_faults: thermoctl.open_faults,
            fleet_path: (s.fleet_path)(),
            storage: Some(read_storage_report(
                &s.sys_root,
                None,
                Some(&s.data_path),
                None,
            )),
        };
        send_heartbeat(&s.client, &heartbeat, &s.apartment, &s.buffer_path)
    }
}

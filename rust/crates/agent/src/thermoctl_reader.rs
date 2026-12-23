//! What a heartbeat needs from the base station (`agent/thermoctl_reader.py`):
//! thermoctl's health endpoint and the system values. Never invents a value.
//! The thermoctl address and token file are local configuration only.

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;
use std::time::Duration;

use fleet_protocol::heartbeat::{
    ControlState, DeviceState, OpenFault, SystemState, ThermoctlState,
};
use serde_json::{Value, json};

use crate::http::{Client, Request};
use crate::pytext;

pub const DEFAULT_THERMOCTL_URL: &str = "http://127.0.0.1:8000";
pub const THERMOCTL_TOKEN_FILENAME: &str = "thermoctl-token";
const TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Debug, Clone)]
pub struct ThermoctlSnapshot {
    pub thermoctl: ThermoctlState,
    pub control: Option<ControlState>,
    pub devices: Option<DeviceState>,
    pub open_faults: Vec<OpenFault>,
}

fn unreachable(reason: &str) -> ThermoctlSnapshot {
    warning!("thermoctl not readable: {reason}");
    ThermoctlSnapshot {
        thermoctl: ThermoctlState {
            version: None,
            reachable: false,
            mode: None,
        },
        control: None,
        devices: None,
        open_faults: Vec::new(),
    }
}

/// A fault this agent does not understand is left out, it does not make the
/// whole of thermoctl look unreachable.
fn faults(raw: &Value) -> Vec<OpenFault> {
    let entries = raw.as_array().map(Vec::as_slice).unwrap_or_default();
    entries
        .iter()
        .filter_map(|entry| {
            let fault = serde_json::from_value(entry.clone()).ok();
            if fault.is_none() {
                warning!("thermoctl reported a fault this agent does not understand.");
            }
            fault
        })
        .collect()
}

fn parse(body: &[u8]) -> Option<ThermoctlSnapshot> {
    let body: Value = serde_json::from_slice(body).ok()?;
    let thermoctl = json!({
        "version": body.get("version")?,
        "reachable": true,
        "mode": body.get("mode")?,
    });
    Some(ThermoctlSnapshot {
        thermoctl: serde_json::from_value(thermoctl).ok()?,
        control: Some(serde_json::from_value(body.get("control")?.clone()).ok()?),
        devices: Some(serde_json::from_value(body.get("devices")?.clone()).ok()?),
        open_faults: faults(body.get("open_faults")?),
    })
}

pub fn snapshot_from_response(status: u16, body: &[u8]) -> ThermoctlSnapshot {
    // 401/403: token wrong or without health.read; 404: thermoctl too old.
    if status != 200 {
        return unreachable(&format!("GET /api/v1/health answered {status}"));
    }
    parse(body).unwrap_or_else(|| unreachable("unexpected answer"))
}

pub fn read_thermoctl(base_url: &str, token_file: &Path) -> ThermoctlSnapshot {
    let shown = token_file.display();
    let token = match fs::read(token_file) {
        Ok(bytes) if bytes.is_ascii() => String::from_utf8_lossy(&bytes).into_owned(),
        _ => return unreachable(&format!("token file {shown} unreadable")),
    };
    let token = pytext::strip(&token);
    if token.is_empty() || token.chars().any(pytext::is_space) {
        return unreachable(&format!("token file {shown} does not hold one token"));
    }
    let Ok(client) = Client::local(base_url, None) else {
        return unreachable("invalid thermoctl address");
    };
    client.set_bearer(Some(token));
    match client.send(Request::get("/api/v1/health").timeout(TIMEOUT)) {
        Ok(response) => snapshot_from_response(response.status, &response.body),
        Err(error) => unreachable(&error.to_string()),
    }
}

fn uptime(proc_root: &Path) -> Option<u64> {
    let text = fs::read_to_string(proc_root.join("uptime")).ok()?;
    let first = text.split(pytext::is_space).find(|word| !word.is_empty())?;
    let seconds = pytext::float(first)?.trunc();
    (seconds.is_finite() && seconds >= 0.0).then_some(seconds as u64)
}

/// `MemTotal`, `MemFree` and `MemAvailable` in bytes, as far as present.
pub fn read_memory_usage(meminfo: &Path) -> Option<BTreeMap<&'static str, i64>> {
    let text = fs::read_to_string(meminfo).ok()?;
    let mut found = BTreeMap::new();
    for line in pytext::splitlines(&text) {
        let Some((key, rest)) = line.split_once(':') else {
            continue;
        };
        let wanted = ["MemTotal", "MemFree", "MemAvailable"]
            .into_iter()
            .find(|wanted| *wanted == key);
        let value = pytext::strip(rest)
            .strip_suffix("kB")
            .and_then(pytext::integer);
        if let (Some(key), Some(value)) = (wanted, value) {
            found.insert(key, value.saturating_mul(1024));
        }
    }
    (!found.is_empty()).then_some(found)
}

fn memory_free_percent(meminfo: &Path) -> Option<u8> {
    let memory = read_memory_usage(meminfo)?;
    let total = *memory.get("MemTotal").filter(|&&total| total != 0)?;
    share(*memory.get("MemAvailable")? as f64, total as f64)
}

fn share(part: f64, whole: f64) -> Option<u8> {
    let percent = (100.0 * part / whole).round_ties_even();
    (0.0..=100.0).contains(&percent).then_some(percent as u8)
}

#[derive(Debug, Clone, Copy)]
pub struct DiskUsage {
    pub total_bytes: u64,
    pub used_bytes: u64,
    pub free_bytes: u64,
}

pub fn read_disk_usage(path: &Path) -> Option<DiskUsage> {
    let found = rustix::fs::statvfs(path).ok()?;
    let bytes = |blocks: u64| blocks.saturating_mul(found.f_frsize);
    Some(DiskUsage {
        total_bytes: bytes(found.f_blocks),
        used_bytes: bytes(found.f_blocks.saturating_sub(found.f_bfree)),
        free_bytes: bytes(found.f_bavail),
    })
}

/// Free share of the file system that holds `path` (thermoctl's data, not the
/// container's own root).
fn disk_free_percent(path: &Path) -> Option<u8> {
    let disk = read_disk_usage(path).filter(|disk| disk.total_bytes > 0)?;
    share(disk.free_bytes as f64, disk.total_bytes as f64)
}

pub fn read_system_state(
    proc_root: &Path,
    data_path: &Path,
    clock_drift_s: Option<f64>,
) -> SystemState {
    SystemState {
        uptime_s: uptime(proc_root),
        memory_free_percent: memory_free_percent(&proc_root.join("meminfo")),
        disk_free_percent: disk_free_percent(data_path),
        clock_drift_s,
    }
}

//! Forwards the anonymous Zigbee snapshot thermoctl writes
//! (`agent/zigbee_report.py`).

use std::path::Path;
use std::time::Duration;

use fleet_protocol::zigbee_topology::{MAX_REPORT_BYTES, ZigbeeTopology};
use jiff::Timestamp;

use crate::http::{Client, Request};
use crate::safe_io::read_bytes_safe;
use crate::sync::Event;

pub const DEFAULT_SNAPSHOT_PATH: &str = "/var/lib/thermoctl/zigbee-topology.json";
pub const REPORT_INTERVAL: Duration = Duration::from_secs(120);

/// Another user writes this file: no symlink, no FIFO, bounded size.
pub fn read_snapshot(path: &Path) -> Option<ZigbeeTopology> {
    let snapshot = match read_bytes_safe(path, MAX_REPORT_BYTES) {
        Ok(None) => return None,
        Ok(Some(body)) if body.len() <= MAX_REPORT_BYTES => serde_json::from_slice(&body).ok(),
        _ => None,
    };
    if snapshot.is_none() {
        warning!("The local anonymous Zigbee snapshot could not be read.");
    }
    snapshot
}

fn send_snapshot(client: &Client, snapshot: &ZigbeeTopology) -> bool {
    let Ok(body) = serde_json::to_string(snapshot) else {
        return false;
    };
    client
        .send(Request::post("/v1/zigbee-topology").json(body))
        .is_ok_and(|response| (200..300).contains(&response.status))
}

/// Sends the snapshot if it is newer than the last one fleet accepted.
pub fn report_once(client: &Client, path: &Path, last_sent: &mut Option<Timestamp>) {
    let Some(snapshot) = read_snapshot(path) else {
        return;
    };
    let taken_at = snapshot.taken_at.instant();
    if taken_at == *last_sent {
        return;
    }
    if send_snapshot(client, &snapshot) {
        *last_sent = taken_at;
    } else {
        warning!("Fleet did not accept the Zigbee snapshot; will retry.");
    }
}

pub fn report_loop(client: &Client, path: &Path, stop: &Event) {
    let mut last_sent = None;
    while !stop.is_set() {
        report_once(client, path, &mut last_sent);
        stop.wait(REPORT_INTERVAL);
    }
}

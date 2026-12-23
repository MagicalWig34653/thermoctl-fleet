//! thermoctl's fault webhook and the fleet's envelope for it.

use serde::{Deserialize, Serialize};

use crate::model::{Validate, ValidationError, non_empty};
use crate::{DateTime, FaultKind};

/// The webhook payload of thermoctl, unchanged; the German names are its wire
/// format.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Event {
    pub schluessel: String,
    pub schwere: String,
    pub titel: String,
    pub text: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct FaultEvent {
    pub kind: Option<FaultKind>,
    pub key: String,
    pub timestamp: DateTime,
    pub message: String,
}

model!(Event, FaultEvent);

impl Validate for Event {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("schluessel", &self.schluessel)?;
        non_empty("schwere", &self.schwere)?;
        non_empty("titel", &self.titel)?;
        non_empty("text", &self.text)
    }
}

impl Validate for FaultEvent {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("key", &self.key)?;
        non_empty("message", &self.message)
    }
}

/// `None` means "other report"; `sensor:` is deliberately ambiguous.
pub fn fault_kind_from_key(key: &str) -> Option<FaultKind> {
    [
        ("zigbee2mqtt:", FaultKind::BridgeFault),
        ("tenant-report:", FaultKind::TenantReport),
        ("fenster:", FaultKind::WindowAlarm),
        ("schaltbefehl:", FaultKind::CommandFailure),
    ]
    .into_iter()
    .find_map(|(prefix, kind)| key.starts_with(prefix).then_some(kind))
}

/// Never reads `titel` or `text`: they carry tenant data.
pub fn fault_event_from_event(event: &Event, received: DateTime) -> FaultEvent {
    let kind = fault_kind_from_key(&event.schluessel);
    let label = match kind {
        Some(FaultKind::SensorFault) => "sensor fault",
        Some(FaultKind::BridgeFault) => "bridge fault",
        Some(FaultKind::CommandFailure) => "command failure",
        Some(FaultKind::StuckSensor) => "stuck reading",
        Some(FaultKind::WindowAlarm) => "window alarm",
        Some(FaultKind::TenantReport) => "tenant report",
        None => "other report",
    };
    FaultEvent {
        kind,
        key: event.schluessel.clone(),
        timestamp: received,
        message: format!("{label}: {}", event.schluessel),
    }
}

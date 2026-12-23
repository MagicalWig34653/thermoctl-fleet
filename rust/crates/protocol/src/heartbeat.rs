//! The heartbeat. No temperatures, setpoints, schedules or tenant data.

use serde::{Deserialize, Serialize};

use crate::DateTime;
use crate::lax::lax;
use crate::model::{Validate, ValidationError, ensure, length, lower_hex, range};

pub const MAX_CATCH_UP_HEARTBEATS: usize = 240;
pub const MAX_PER_DEVICE_ENTRIES: usize = 128;
pub const MAX_TEXT_LENGTH: usize = 128;

str_enum!(FaultKind {
    SensorFault = "sensor_fault",
    BridgeFault = "bridge_fault",
    CommandFailure = "command_failure",
    StuckSensor = "stuck_sensor",
    WindowAlarm = "window_alarm",
    TenantReport = "tenant_report",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct OpenFault {
    pub kind: FaultKind,
    pub since: DateTime,
    pub zone: String,
}

/// `None`: the agent could not read the value.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct ThermoctlState {
    pub version: Option<String>,
    #[serde(deserialize_with = "lax")]
    pub reachable: bool,
    pub mode: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct ControlState {
    pub last_decision: Option<DateTime>,
    #[serde(deserialize_with = "lax")]
    pub zones: u64,
    #[serde(deserialize_with = "lax")]
    pub zones_with_heat_demand: u64,
    #[serde(deserialize_with = "lax")]
    pub zones_without_reading: u64,
}

/// Opaque device id, battery and signal only; a name cannot be expressed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct PerDeviceState {
    pub device_id: String,
    #[serde(default, deserialize_with = "lax")]
    pub battery_percent: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub signal_quality: Option<u8>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct DeviceState {
    pub zigbee_bridge: String,
    #[serde(default, deserialize_with = "lax")]
    pub weakest_battery_percent: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub worst_signal_quality: Option<u8>,
    #[serde(deserialize_with = "lax")]
    pub silent_devices: u64,
    #[serde(default)]
    pub per_device: Vec<PerDeviceState>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct SystemState {
    #[serde(default, deserialize_with = "lax")]
    pub uptime_s: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub memory_free_percent: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub disk_free_percent: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub clock_drift_s: Option<f64>,
}

str_enum!(FleetPath {
    Primary = "primary",
    Fallback = "fallback",
});

str_enum!(PathState {
    Ok = "ok",
    Failing = "failing",
    Unknown = "unknown",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct FleetPathReport {
    pub active: FleetPath,
    pub primary: PathState,
    pub fallback: Option<PathState>,
}

str_enum!(StorageMedium {
    Emmc = "emmc",
    Sd = "sd",
    Other = "other",
});

/// Storage wear telemetry.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct StorageReport {
    pub medium: StorageMedium,
    #[serde(default, deserialize_with = "lax")]
    pub life_time_a: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub life_time_b: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub pre_eol: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub written_bytes_since_boot: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub fs_errors: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub data_free_percent: Option<u8>,
    #[serde(default, deserialize_with = "lax")]
    pub staging_used_bytes: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Heartbeat {
    pub apartment: String,
    pub sent_at: DateTime,
    pub agent: String,
    #[serde(deserialize_with = "lax")]
    pub protocol_version: u64,
    pub thermoctl: ThermoctlState,
    /// `None` when thermoctl could not be read.
    pub control: Option<ControlState>,
    pub devices: Option<DeviceState>,
    pub system: SystemState,
    #[serde(default)]
    pub open_faults: Vec<OpenFault>,
    pub fleet_path: Option<FleetPathReport>,
    pub storage: Option<StorageReport>,
}

model!(
    OpenFault,
    ThermoctlState,
    ControlState,
    PerDeviceState,
    DeviceState,
    SystemState,
    FleetPathReport,
    StorageReport,
    Heartbeat,
);

fn percent(field: &str, value: Option<u8>) -> Result<(), ValidationError> {
    value.map_or(Ok(()), |v| range(field, v, 0, 100))
}

fn text(field: &str, value: &str) -> Result<(), ValidationError> {
    length(field, value, 0, MAX_TEXT_LENGTH)
}

impl Validate for OpenFault {
    fn validate(&self) -> Result<(), ValidationError> {
        text("zone", &self.zone)
    }
}

impl Validate for ThermoctlState {
    fn validate(&self) -> Result<(), ValidationError> {
        self.version
            .as_ref()
            .map_or(Ok(()), |v| text("version", v))?;
        self.mode.as_ref().map_or(Ok(()), |v| text("mode", v))
    }
}

impl Validate for ControlState {}

impl Validate for PerDeviceState {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(
            self.device_id
                .strip_prefix("0x")
                .is_some_and(|hex| lower_hex(hex, 16)),
            "device_id: not a device address",
        )?;
        percent("battery_percent", self.battery_percent)?;
        percent("signal_quality", self.signal_quality)
    }
}

impl Validate for DeviceState {
    fn validate(&self) -> Result<(), ValidationError> {
        text("zigbee_bridge", &self.zigbee_bridge)?;
        percent("weakest_battery_percent", self.weakest_battery_percent)?;
        percent("worst_signal_quality", self.worst_signal_quality)?;
        ensure(
            self.per_device.len() <= MAX_PER_DEVICE_ENTRIES,
            "per_device: too many",
        )?;
        self.per_device.iter().try_for_each(Validate::validate)
    }
}

impl Validate for SystemState {
    fn validate(&self) -> Result<(), ValidationError> {
        percent("memory_free_percent", self.memory_free_percent)?;
        percent("disk_free_percent", self.disk_free_percent)?;
        ensure(
            self.clock_drift_s.is_none_or(f64::is_finite),
            "clock_drift_s: must be finite",
        )
    }
}

impl Validate for FleetPathReport {}

impl Validate for StorageReport {
    fn validate(&self) -> Result<(), ValidationError> {
        for life_time in [self.life_time_a, self.life_time_b].into_iter().flatten() {
            range("life_time", life_time, 1, 11)?;
        }
        self.pre_eol.map_or(Ok(()), |v| range("pre_eol", v, 1, 3))?;
        percent("data_free_percent", self.data_free_percent)
    }
}

impl Validate for Heartbeat {
    fn validate(&self) -> Result<(), ValidationError> {
        length("apartment", &self.apartment, 1, MAX_TEXT_LENGTH)?;
        text("agent", &self.agent)?;
        range("protocol_version", self.protocol_version, 1, u64::MAX)?;
        self.thermoctl.validate()?;
        self.devices.as_ref().map_or(Ok(()), Validate::validate)?;
        self.system.validate()?;
        self.open_faults.iter().try_for_each(Validate::validate)?;
        self.storage.as_ref().map_or(Ok(()), Validate::validate)
    }
}

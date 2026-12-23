//! Desired state of the four containers of an apartment.

use std::collections::HashSet;
use std::net::{IpAddr, Ipv6Addr};

use serde::{Deserialize, Serialize};

use crate::TimeOfDay;
use crate::lax::lax;
use crate::model::{Validate, ValidationError, ensure, length, lower_hex, non_empty, range};

/// The agent starts only images whose digest matches.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct ServiceState {
    pub image: String,
    pub version: String,
    pub digest: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Services {
    pub thermoctl: ServiceState,
    pub zigbee2mqtt: ServiceState,
    pub mosquitto: ServiceState,
    pub agent: ServiceState,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct UpdateWindow {
    pub from_: TimeOfDay,
    pub until: TimeOfDay,
    #[serde(deserialize_with = "lax")]
    pub not_below_outdoor_temp_c: f64,
}

/// External Zigbee2MQTT instance. There is no password field by construction;
/// `host == ""` means explicitly off.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct Z2mExternalConfig {
    pub host: String,
    #[serde(default = "default_port", deserialize_with = "lax")]
    pub port: u16,
    #[serde(default, deserialize_with = "lax")]
    pub tls: bool,
    pub ca_cert: Option<String>,
    pub username: Option<String>,
    pub password_file: Option<String>,
    pub client_id: Option<String>,
    #[serde(default = "default_base_topic")]
    pub base_topic: String,
    #[serde(default)]
    pub devices: Vec<String>,
    #[serde(default, deserialize_with = "lax")]
    pub allow_switching: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct DesiredState {
    #[serde(deserialize_with = "lax")]
    pub revision: u64,
    pub services: Services,
    pub window: UpdateWindow,
    /// `None`: the fleet states nothing about the gateway.
    pub z2m_external: Option<Z2mExternalConfig>,
}

/// Payload of the SSE `desired_state` event; deliberately not a command.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct DesiredStateEvent {
    pub desired_state: DesiredState,
    #[serde(deserialize_with = "lax")]
    pub pilot_mode: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct DesiredStateOutcomeReport {
    #[serde(deserialize_with = "lax")]
    pub revision: u64,
    #[serde(deserialize_with = "lax")]
    pub successful: bool,
    pub reason: String,
    pub service: Option<String>,
}

model!(
    ServiceState,
    Services,
    UpdateWindow,
    Z2mExternalConfig,
    DesiredState,
    DesiredStateEvent,
    DesiredStateOutcomeReport,
);

impl Validate for ServiceState {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("image", &self.image)?;
        non_empty("version", &self.version)?;
        ensure(
            self.digest
                .strip_prefix("sha256:")
                .is_some_and(|hex| lower_hex(hex, 64)),
            "digest: not a sha256 digest",
        )
    }
}

impl Validate for Services {
    fn validate(&self) -> Result<(), ValidationError> {
        self.thermoctl.validate()?;
        self.zigbee2mqtt.validate()?;
        self.mosquitto.validate()?;
        self.agent.validate()
    }
}

impl Validate for UpdateWindow {}

fn default_port() -> u16 {
    1883
}

fn default_base_topic() -> String {
    "zigbee2mqtt".to_owned()
}

fn has_control_character(value: &str) -> bool {
    value.chars().any(|c| c < ' ' || c == '\u{7f}')
}

fn is_dns_label(label: &str) -> bool {
    let bytes = label.as_bytes();
    (1..=63).contains(&bytes.len())
        && bytes
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || *b == b'-')
        && !label.starts_with('-')
        && !label.ends_with('-')
}

/// As Python's `ip_address`, which also takes an IPv6 zone id.
fn is_ip_address(value: &str) -> bool {
    match value.split_once('%') {
        Some((address, zone)) => {
            !zone.is_empty() && !zone.contains('%') && address.parse::<Ipv6Addr>().is_ok()
        }
        None => value.parse::<IpAddr>().is_ok(),
    }
}

impl Z2mExternalConfig {
    pub fn enabled(&self) -> bool {
        !self.host.is_empty()
    }

    fn off() -> Self {
        Self {
            host: String::new(),
            port: default_port(),
            tls: false,
            ca_cert: None,
            username: None,
            password_file: None,
            client_id: None,
            base_topic: default_base_topic(),
            devices: Vec::new(),
            allow_switching: false,
        }
    }
}

impl Validate for Z2mExternalConfig {
    fn validate(&self) -> Result<(), ValidationError> {
        length("host", &self.host, 0, 253)?;
        ensure(
            self.host.is_empty()
                || is_ip_address(&self.host)
                || self.host.split('.').all(is_dns_label),
            "host: must be a bare DNS name or IP address",
        )?;
        range("port", self.port, 1, u16::MAX)?;
        for path in [&self.ca_cert, &self.password_file].into_iter().flatten() {
            ensure(
                path.starts_with('/')
                    && path.chars().count() <= 255
                    && !has_control_character(path)
                    && !path.split('/').any(|part| part == ".."),
                "file reference: must be a clean absolute path",
            )?;
        }
        for text in [&self.username, &self.client_id].into_iter().flatten() {
            length("username/client_id", text, 1, 128)?;
            ensure(
                !has_control_character(text),
                "username/client_id: control characters",
            )?;
        }
        length("base_topic", &self.base_topic, 1, 128)?;
        ensure(
            !has_control_character(&self.base_topic)
                && !self.base_topic.contains(['#', '+', ' '])
                && !self.base_topic.split('/').any(str::is_empty),
            "base_topic: not a plain topic",
        )?;
        ensure(self.devices.len() <= 64, "devices: too many")?;
        for name in &self.devices {
            length("devices", name, 1, 128)?;
            ensure(!has_control_character(name), "devices: control characters")?;
        }
        ensure(
            self.devices.iter().collect::<HashSet<_>>().len() == self.devices.len(),
            "devices: names must be unique",
        )?;
        ensure(
            self.enabled() || *self == Self::off(),
            "host: empty (off) requires every other field at its default",
        )
    }
}

impl Validate for DesiredState {
    fn validate(&self) -> Result<(), ValidationError> {
        self.services.validate()?;
        self.z2m_external
            .as_ref()
            .map_or(Ok(()), Validate::validate)
    }
}

impl Validate for DesiredStateEvent {
    fn validate(&self) -> Result<(), ValidationError> {
        self.desired_state.validate()
    }
}

impl Validate for DesiredStateOutcomeReport {}

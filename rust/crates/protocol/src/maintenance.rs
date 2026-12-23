//! Maintenance access: grants, requests and bounded, technical results.

use std::collections::HashSet;
use std::time::Duration;

use base64::Engine;
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;

use crate::DateTime;
use crate::lax::{lax, required};
use crate::model::{Validate, ValidationError, ensure, length, lower_hex, range};

pub const GRANT_SIGNATURE_CONTEXT: &[u8] = b"thermoctl-fleet-maintenance-grant-v1\n";
pub const DEFAULT_GRANT_DURATION: Duration = Duration::from_secs(8 * 3600);
pub const MAX_GRANT_DURATION: Duration = Duration::from_secs(24 * 3600);
pub const MAX_SHELL_GRANT_DURATION: Duration = Duration::from_secs(3600);
pub const MAX_FIX_GRANT_DURATION: Duration = Duration::from_secs(3600);
pub const MAX_PROBE_OUTPUT: u32 = i32::MAX as u32;
pub const SHELL_COMMAND_TIMEOUT_S: u64 = 15;
pub const MAX_SHELL_COMMAND_LENGTH: usize = 2000;
pub const MAX_SHELL_OUTPUT_BYTES: usize = 32 * 1024;
pub const GRANT_CLOCK_SKEW: Duration = Duration::from_secs(5 * 60);
pub const MAINTENANCE_REQUEST_EXPIRY: Duration = Duration::from_secs(2 * 60);
pub const MAX_LOG_LINES: u16 = 200;
pub const MAX_LOG_LINE_LENGTH: usize = 500;
pub const MCP_SERVER_NAME: &str = "thermoctl-fleet-mcp";
pub const MCP_TOKEN_PREFIX: &str = "fmcp_";

str_enum!(ToolClass {
    See = "see",
    Check = "check",
    Shell = "shell",
    Fix = "fix",
});

str_enum!(
    /// The closed tool list.
    MaintenanceTool {
        SystemStatus = "system_status",
        Services = "services",
        Network = "network",
        Zigbee = "zigbee",
        Logs = "logs",
        ConnectivityCheck = "connectivity_check",
        SelfTest = "self_test",
        Shell = "shell",
        ControlProbe = "control_probe",
        ControlProbeStatus = "control_probe_status",
    }
);

impl MaintenanceTool {
    pub fn class(self) -> ToolClass {
        match self {
            Self::SystemStatus
            | Self::Services
            | Self::Network
            | Self::Zigbee
            | Self::Logs
            | Self::ControlProbeStatus => ToolClass::See,
            Self::ConnectivityCheck | Self::SelfTest => ToolClass::Check,
            Self::Shell => ToolClass::Shell,
            Self::ControlProbe => ToolClass::Fix,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct MaintenanceGrant {
    pub grant_id: String,
    pub apartment_id: String,
    pub classes: Vec<ToolClass>,
    pub person: String,
    pub reason: String,
    pub not_before: DateTime,
    pub expires_at: DateTime,
}

pub fn encode_signature(raw: &[u8]) -> String {
    crate::registration::encode_bytes(raw)
}

/// Stricter than the Python helper, which silently drops foreign characters.
pub fn decode_signature(text: &str) -> Result<Vec<u8>, ValidationError> {
    base64::engine::general_purpose::URL_SAFE_NO_PAD
        .decode(text.trim_end_matches('='))
        .map_err(|_| ValidationError("signature is not base64url".to_owned()))
}

pub fn grant_signing_message(payload: &str) -> Vec<u8> {
    [GRANT_SIGNATURE_CONTEXT, payload.as_bytes()].concat()
}

/// `payload` is the exact signed text; verify it before reading it.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct SignedGrant {
    pub payload: String,
    pub signature: String,
}

redacted_debug!(SignedGrant {});

impl SignedGrant {
    pub fn grant(&self) -> Result<MaintenanceGrant, serde_json::Error> {
        serde_json::from_str(&self.payload)
    }
}

/// Either a tool call (`tool` and `grant`) or a revocation.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct MaintenanceRequest {
    pub request_id: String,
    pub expires_at: DateTime,
    pub tool: Option<MaintenanceTool>,
    pub grant: Option<SignedGrant>,
    #[serde(default, deserialize_with = "lax")]
    pub lines: Option<u16>,
    pub revoke_grant_id: Option<String>,
    pub command: Option<String>,
    #[serde(default, deserialize_with = "lax")]
    pub output: Option<u32>,
}

redacted_debug!(MaintenanceRequest {
    request_id,
    expires_at,
    tool,
    lines,
    revoke_grant_id,
    output
});

/// The `kind` tag of an output model.
macro_rules! tag {
    ($name:ident = $text:literal) => {
        str_enum!($name { Value = $text });

        impl Default for $name {
            fn default() -> Self {
                Self::Value
            }
        }
    };
}

tag!(ServicesKind = "services");
tag!(SystemStatusKind = "system_status");
tag!(NetworkKind = "network");
tag!(ZigbeeKind = "zigbee");
tag!(LogsKind = "logs");
tag!(ShellKind = "shell");
tag!(ControlProbeKind = "control_probe");
tag!(ControlProbeStatusKind = "control_probe_status");

str_enum!(CheckKind {
    ConnectivityCheck = "connectivity_check",
    SelfTest = "self_test",
});

str_enum!(ServiceName {
    Thermoctl = "thermoctl",
    Zigbee2mqtt = "zigbee2mqtt",
    Mosquitto = "mosquitto",
    MatterBridge = "matter-bridge",
    Agent = "agent",
});

pub const SERVICE_NAMES: &[ServiceName] = ServiceName::ALL;

str_enum!(ContainerStatus {
    Created = "created",
    Running = "running",
    Paused = "paused",
    Restarting = "restarting",
    Removing = "removing",
    Exited = "exited",
    Dead = "dead",
});

str_enum!(HealthStatus {
    Starting = "starting",
    Healthy = "healthy",
    Unhealthy = "unhealthy",
    NoCheck = "none",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ServiceState {
    pub name: ServiceName,
    #[serde(deserialize_with = "lax")]
    pub present: bool,
    pub status: Option<ContainerStatus>,
    pub health: Option<HealthStatus>,
    #[serde(default, deserialize_with = "lax")]
    pub restart_count: Option<u64>,
    pub image_digest: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ServicesOutput {
    #[serde(default)]
    pub kind: ServicesKind,
    pub services: Vec<ServiceState>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct SystemStatusOutput {
    #[serde(default)]
    pub kind: SystemStatusKind,
    #[serde(deserialize_with = "required")]
    pub agent_version: Option<String>,
    pub clock_utc: DateTime,
    #[serde(deserialize_with = "lax")]
    pub clock_plausible: bool,
    #[serde(deserialize_with = "lax")]
    pub rtc_present: bool,
    #[serde(default, deserialize_with = "lax")]
    pub uptime_s: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub load_1m: Option<f64>,
    #[serde(default, deserialize_with = "lax")]
    pub memory_total_bytes: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub memory_available_bytes: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub disk_total_bytes: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub disk_free_bytes: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub soc_temperature_c: Option<f64>,
    #[serde(default, deserialize_with = "lax")]
    pub throttled_flags: Option<u64>,
}

str_enum!(InterfaceKind {
    Ethernet = "ethernet",
    Wifi = "wifi",
    Wireguard = "wireguard",
    Mobile = "mobile",
    Other = "other",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct NetworkInterface {
    pub kind: InterfaceKind,
    #[serde(deserialize_with = "lax")]
    pub up: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct NetworkOutput {
    #[serde(default)]
    pub kind: NetworkKind,
    pub interfaces: Vec<NetworkInterface>,
    #[serde(deserialize_with = "lax")]
    pub default_route: Option<bool>,
    #[serde(deserialize_with = "lax")]
    pub dns_servers: Option<u8>,
}

str_enum!(ZigbeeRole {
    Coordinator = "coordinator",
    Router = "router",
    EndDevice = "end_device",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ZigbeeNode {
    #[serde(deserialize_with = "lax")]
    pub number: u64,
    pub role: ZigbeeRole,
    #[serde(default, deserialize_with = "lax")]
    pub depth: Option<u64>,
    #[serde(default, deserialize_with = "lax")]
    pub lqi: Option<u8>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ZigbeeOutput {
    #[serde(default)]
    pub kind: ZigbeeKind,
    #[serde(deserialize_with = "required")]
    pub snapshot_taken_at: Option<DateTime>,
    #[serde(deserialize_with = "lax")]
    pub coordinator_present: bool,
    #[serde(deserialize_with = "lax")]
    pub routers: u64,
    #[serde(deserialize_with = "lax")]
    pub end_devices: u64,
    #[serde(deserialize_with = "lax")]
    pub weak_links: u64,
    pub nodes: Vec<ZigbeeNode>,
}

str_enum!(LogSource {
    Thermoctl = "thermoctl",
});

redacted_debug!(LogsOutput {
    kind,
    source,
    dropped_lines
});

#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct LogsOutput {
    #[serde(default)]
    pub kind: LogsKind,
    pub source: LogSource,
    pub lines: Vec<String>,
    #[serde(deserialize_with = "lax")]
    pub dropped_lines: u64,
}

str_enum!(CheckName {
    FleetDns = "fleet_dns",
    FleetTcp = "fleet_tcp",
    FleetTls = "fleet_tls",
    StateDirWritable = "state_dir_writable",
    LocalLogWritable = "local_log_writable",
    ClockPlausible = "clock_plausible",
    DockerSocket = "docker_socket",
    MaintenanceKeyPresent = "maintenance_key_present",
});

str_enum!(CheckError {
    Timeout = "timeout",
    Refused = "refused",
    Dns = "dns",
    Tls = "tls",
    Unreachable = "unreachable",
    Failed = "failed",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct CheckItem {
    pub name: CheckName,
    #[serde(deserialize_with = "lax")]
    pub ok: bool,
    #[serde(default, deserialize_with = "lax")]
    pub duration_ms: Option<u64>,
    pub error: Option<CheckError>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct CheckOutput {
    pub kind: CheckKind,
    pub checks: Vec<CheckItem>,
}

/// `output` goes to the caller only; the fleet never stores it.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ShellOutput {
    #[serde(default)]
    pub kind: ShellKind,
    #[serde(deserialize_with = "lax")]
    pub exit_code: Option<u8>,
    #[serde(deserialize_with = "lax")]
    pub timed_out: bool,
    #[serde(deserialize_with = "lax")]
    pub truncated: bool,
    #[serde(deserialize_with = "lax")]
    pub duration_ms: u64,
    pub output: String,
}

redacted_debug!(ShellOutput {
    kind,
    exit_code,
    timed_out,
    truncated,
    duration_ms
});

str_enum!(
    /// thermoctl's fixed refusal codes.
    ProbeRejection {
        DryRun = "trockenlauf",
        UnknownOutput = "unbekannter_ausgang",
        ProbeRunning = "probe_laeuft",
        Paused = "pause",
        EmergencyMode = "notbetrieb",
        NoDecision = "keine_entscheidung",
        AlreadyOn = "bereits_an",
        MinimumDuration = "mindestdauer",
    }
);

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ControlProbeOutput {
    #[serde(default)]
    pub kind: ControlProbeKind,
    #[serde(deserialize_with = "lax")]
    pub accepted: bool,
    #[serde(deserialize_with = "required")]
    pub rejection: Option<ProbeRejection>,
    #[serde(deserialize_with = "required")]
    pub ends_at: Option<DateTime>,
}

str_enum!(SwitchResult {
    Executed = "executed",
    Failed = "failed",
    Suppressed = "suppressed",
    Pending = "pending",
});

/// Output numbers only: no name, no reading.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ControlProbeStatusOutput {
    #[serde(default)]
    pub kind: ControlProbeStatusKind,
    #[serde(deserialize_with = "outputs")]
    pub outputs: Vec<u32>,
    #[serde(deserialize_with = "lax")]
    pub active_output: Option<u32>,
    #[serde(deserialize_with = "required")]
    pub active_until: Option<DateTime>,
    #[serde(deserialize_with = "required")]
    pub last_switch: Option<SwitchResult>,
}

fn outputs<'de, D: Deserializer<'de>>(source: D) -> Result<Vec<u32>, D::Error> {
    #[derive(Deserialize)]
    struct Number(#[serde(deserialize_with = "lax")] u32);
    let numbers = Vec::<Number>::deserialize(source)?;
    Ok(numbers.into_iter().map(|number| number.0).collect())
}

macro_rules! outputs {
    ($($variant:ident($type:ty) = $($tag:literal)|+),+ $(,)?) => {
        /// Union of the output models, told apart by `kind`.
        #[derive(Debug, Clone, PartialEq, Serialize)]
        #[serde(untagged)]
        pub enum MaintenanceOutput {
            $($variant($type)),+
        }

        impl<'de> Deserialize<'de> for MaintenanceOutput {
            fn deserialize<D: Deserializer<'de>>(source: D) -> Result<Self, D::Error> {
                use serde::de::Error;
                let value = Value::deserialize(source)?;
                match value.get("kind").and_then(Value::as_str) {
                    $(Some($($tag)|+) => serde_json::from_value(value)
                        .map(Self::$variant)
                        .map_err(D::Error::custom),)+
                    _ => Err(D::Error::custom("output: missing or unknown kind")),
                }
            }
        }

        impl Validate for MaintenanceOutput {
            fn validate(&self) -> Result<(), ValidationError> {
                match self {
                    $(Self::$variant(output) => output.validate()),+
                }
            }
        }
    };
}

outputs!(
    Services(ServicesOutput) = "services",
    SystemStatus(SystemStatusOutput) = "system_status",
    Network(NetworkOutput) = "network",
    Zigbee(ZigbeeOutput) = "zigbee",
    Logs(LogsOutput) = "logs",
    Check(CheckOutput) = "connectivity_check" | "self_test",
    Shell(ShellOutput) = "shell",
    ControlProbe(ControlProbeOutput) = "control_probe",
    ControlProbeStatus(ControlProbeStatusOutput) = "control_probe_status",
);

str_enum!(
    /// Fixed reasons; the agent never sends raw error text.
    RejectionReason {
        NotConfigured = "not_configured",
        BadSignature = "bad_signature",
        WrongGateway = "wrong_gateway",
        ClockImplausible = "clock_implausible",
        NotYetValid = "not_yet_valid",
        Expired = "expired",
        Revoked = "revoked",
        ClassNotGranted = "class_not_granted",
        RequestExpired = "request_expired",
        Duplicate = "duplicate",
        NoLocalLog = "no_local_log",
        ToolFailed = "tool_failed",
    }
);

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct MaintenanceResult {
    pub request_id: String,
    #[serde(deserialize_with = "lax")]
    pub ok: bool,
    pub tool: Option<MaintenanceTool>,
    pub rejection: Option<RejectionReason>,
    pub output: Option<MaintenanceOutput>,
}

model!(
    MaintenanceGrant,
    SignedGrant,
    MaintenanceRequest,
    ServiceState,
    ServicesOutput,
    SystemStatusOutput,
    NetworkInterface,
    NetworkOutput,
    ZigbeeNode,
    ZigbeeOutput,
    LogsOutput,
    CheckItem,
    CheckOutput,
    ShellOutput,
    ControlProbeOutput,
    ControlProbeStatusOutput,
    MaintenanceResult,
);

fn hex32(field: &str, value: &str) -> Result<(), ValidationError> {
    ensure(lower_hex(value, 32), &format!("{field}: not 32 hex digits"))
}

fn aware(field: &str, value: &DateTime) -> Result<(), ValidationError> {
    ensure(value.is_aware(), &format!("{field}: needs an offset"))
}

fn all<T: Validate>(field: &str, items: &[T], max: usize) -> Result<(), ValidationError> {
    ensure(items.len() <= max, &format!("{field}: too many"))?;
    items.iter().try_for_each(Validate::validate)
}

impl Validate for MaintenanceGrant {
    fn validate(&self) -> Result<(), ValidationError> {
        hex32("grant_id", &self.grant_id)?;
        length("apartment_id", &self.apartment_id, 1, 128)?;
        range("classes", self.classes.len(), 1, ToolClass::ALL.len())?;
        length("person", &self.person, 1, 255)?;
        length("reason", &self.reason, 1, 500)?;
        let (Some(start), Some(end)) = (
            self.not_before.epoch_micros(),
            self.expires_at.epoch_micros(),
        ) else {
            return Err(ValidationError(
                "grant times need an offset and must lie before the end of year 9999 in UTC"
                    .to_owned(),
            ));
        };
        ensure(
            self.classes.iter().collect::<HashSet<_>>().len() == self.classes.len(),
            "classes must not repeat",
        )?;
        ensure(end > start, "expires_at must be after not_before")?;
        let lasts_at_most = |limit: Duration| end - start <= limit.as_micros() as i128;
        ensure(
            lasts_at_most(MAX_GRANT_DURATION),
            "a grant lasts at most 24 hours",
        )?;
        if self.classes.contains(&ToolClass::Shell) {
            ensure(self.classes.len() == 1, "the shell is granted alone")?;
            ensure(
                lasts_at_most(MAX_SHELL_GRANT_DURATION),
                "a shell grant lasts at most one hour",
            )?;
        }
        ensure(
            !self.classes.contains(&ToolClass::Fix) || lasts_at_most(MAX_FIX_GRANT_DURATION),
            "a fix grant lasts at most one hour",
        )
    }
}

impl Validate for SignedGrant {
    fn validate(&self) -> Result<(), ValidationError> {
        length("payload", &self.payload, 2, 4096)?;
        length("signature", &self.signature, 80, 96)
    }
}

/// One line of printable text: no line breaks, terminal control or bidi
/// characters.
fn is_shell_character(c: char) -> bool {
    !matches!(c,
        '\0'..='\u{8}' | '\u{a}'..='\u{1f}' | '\u{7f}'..='\u{9f}'
        | '\u{200e}' | '\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
}

impl Validate for MaintenanceRequest {
    fn validate(&self) -> Result<(), ValidationError> {
        hex32("request_id", &self.request_id)?;
        aware("expires_at", &self.expires_at)?;
        self.grant.as_ref().map_or(Ok(()), Validate::validate)?;
        self.lines
            .map_or(Ok(()), |v| range("lines", v, 1, MAX_LOG_LINES))?;
        self.revoke_grant_id
            .as_ref()
            .map_or(Ok(()), |v| hex32("revoke_grant_id", v))?;
        if let Some(command) = &self.command {
            length("command", command, 1, MAX_SHELL_COMMAND_LENGTH)?;
            ensure(
                command.chars().all(is_shell_character),
                "command: forbidden character",
            )?;
        }
        self.output
            .map_or(Ok(()), |v| range("output", v, 1, MAX_PROBE_OUTPUT))?;
        let is_call = self.tool.is_some() && self.grant.is_some();
        let is_revoke = self.revoke_grant_id.is_some();
        ensure(
            is_call != is_revoke && !(is_revoke && (self.tool.is_some() || self.grant.is_some())),
            "either a tool call with a grant or a revocation",
        )?;
        ensure(
            self.lines.is_none() || self.tool == Some(MaintenanceTool::Logs),
            "lines only for the logs tool",
        )?;
        ensure(
            self.command.is_some() == (self.tool == Some(MaintenanceTool::Shell)),
            "a command for the shell, and the shell only with a command",
        )?;
        ensure(
            self.output.is_some() == (self.tool == Some(MaintenanceTool::ControlProbe)),
            "an output for the control probe, and the probe only with an output",
        )
    }
}

impl Validate for ServiceState {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(
            self.image_digest.as_ref().is_none_or(|digest| {
                digest
                    .strip_prefix("sha256:")
                    .is_some_and(|hex| lower_hex(hex, 64))
            }),
            "image_digest: not a sha256 digest",
        )
    }
}

impl Validate for ServicesOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        all("services", &self.services, SERVICE_NAMES.len())
    }
}

fn is_version(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes.len() <= 40
        && bytes.first().is_some_and(u8::is_ascii_alphanumeric)
        && bytes
            .iter()
            .all(|b| b.is_ascii_alphanumeric() || b".+-".contains(b))
}

impl Validate for SystemStatusOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(
            self.agent_version.as_deref().is_none_or(is_version),
            "agent_version: not a version",
        )?;
        aware("clock_utc", &self.clock_utc)?;
        ensure(
            self.load_1m.is_none_or(|v| v >= 0.0),
            "load_1m: out of range",
        )?;
        self.soc_temperature_c
            .map_or(Ok(()), |v| range("soc_temperature_c", v, -40.0, 150.0))
    }
}

impl Validate for NetworkInterface {}

impl Validate for NetworkOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        all("interfaces", &self.interfaces, 16)?;
        self.dns_servers
            .map_or(Ok(()), |v| range("dns_servers", v, 0, 16))
    }
}

impl Validate for ZigbeeNode {}

impl Validate for ZigbeeOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        self.snapshot_taken_at
            .as_ref()
            .map_or(Ok(()), |v| aware("snapshot_taken_at", v))?;
        all("nodes", &self.nodes, 512)
    }
}

impl Validate for LogsOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(
            self.lines.len() <= usize::from(MAX_LOG_LINES),
            "lines: too many",
        )?;
        self.lines
            .iter()
            .try_for_each(|line| length("lines", line, 0, MAX_LOG_LINE_LENGTH))
    }
}

impl Validate for CheckItem {}

impl Validate for CheckOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        all("checks", &self.checks, 16)
    }
}

impl Validate for ShellOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        length("output", &self.output, 0, MAX_SHELL_OUTPUT_BYTES)
    }
}

impl Validate for ControlProbeOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        self.ends_at
            .as_ref()
            .map_or(Ok(()), |v| aware("ends_at", v))?;
        ensure(
            self.accepted == self.rejection.is_none(),
            "accepted without a refusal code, refused with one",
        )
    }
}

impl Validate for ControlProbeStatusOutput {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(self.outputs.len() <= 256, "outputs: too many")?;
        for &output in self.outputs.iter().chain(&self.active_output) {
            range("output", output, 1, MAX_PROBE_OUTPUT)?;
        }
        self.active_until
            .as_ref()
            .map_or(Ok(()), |v| aware("active_until", v))
    }
}

impl Validate for MaintenanceResult {
    fn validate(&self) -> Result<(), ValidationError> {
        hex32("request_id", &self.request_id)?;
        self.output.as_ref().map_or(Ok(()), Validate::validate)?;
        ensure(
            self.ok == self.rejection.is_none(),
            "a rejection exactly for a failed result",
        )
    }
}

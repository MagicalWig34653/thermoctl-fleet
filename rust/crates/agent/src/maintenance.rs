//! Maintenance access on the gateway (`agent/maintenance.py`, specification
//! section 7).
//!
//! **This module is the security boundary.** Whatever fleet sends, a tool runs
//! only if, checked here and in this order: a maintenance key is provisioned on
//! this device and the bookkeeping file is readable; the request has not expired
//! and was not seen before; the grant's signature verifies over the exact payload
//! bytes; the grant names this gateway; the local clock is plausible and inside
//! the grant's window; the grant was not revoked; the tool's class is granted; for
//! tools that act, the local log can be written; for the shell, time is left on
//! the grant, and the command is stopped when it ends.

use std::io::{Read, Write};
use std::net::{Shutdown, TcpStream, ToSocketAddrs};
use std::os::unix::fs::FileTypeExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::thread;
use std::time::{Duration, Instant};

use ed25519_dalek::{Signature, VerifyingKey};
use fleet_protocol::maintenance::{
    CheckError, CheckItem, CheckKind, CheckName, CheckOutput, ContainerStatus, ControlProbeOutput,
    GRANT_CLOCK_SKEW, HealthStatus, InterfaceKind, LogSource, LogsOutput,
    MAINTENANCE_REQUEST_EXPIRY, MAX_GRANT_DURATION, MAX_LOG_LINE_LENGTH, MAX_LOG_LINES,
    MAX_SHELL_OUTPUT_BYTES, MaintenanceGrant, MaintenanceOutput, MaintenanceRequest,
    MaintenanceResult, MaintenanceTool, NetworkInterface, NetworkOutput, RejectionReason,
    SERVICE_NAMES, SHELL_COMMAND_TIMEOUT_S, ServiceState, ServicesOutput, ShellOutput,
    SystemStatusOutput, ToolClass, ZigbeeNode, ZigbeeOutput, ZigbeeRole, decode_signature,
    grant_signing_message,
};
use fleet_protocol::zigbee_topology::WEAK_BELOW;
use fleet_protocol::{DateTime, Validate};
use jiff::Timestamp;
use serde::de::DeserializeOwned;
use serde_json::{Map, Value};

use crate::control_probe::ProbeClient;
use crate::docker::Docker;
use crate::http::{self, Client, Request, Trust};
use crate::log_filter::filter_log_lines;
use crate::safe_io::{self, StateError};
use crate::{pytext, zigbee_report};

/// Before this, the device clock is not trusted (no RTC, no time sync yet).
const EARLIEST_PLAUSIBLE_TIME: i64 = 1_767_225_600;
pub const DEFAULT_PUBLIC_KEY_PATH: &str = "/boot/firmware/thermoctl/maintenance-public-key.txt";
pub const STATE_FILENAME: &str = "maintenance_state.json";
pub const DEFAULT_SHELL_SOCKET: &str = "/run/thermoctl-shell/shell.sock";

/// Beyond this many live entries the agent refuses until some expire, so that a
/// flood can never push a real one out.
const MAX_ENTRIES: usize = 1000;
const STATE_MAX_BYTES: usize = 256 * 1024;
const RECENT_RESULTS: usize = 50;
const DEFAULT_LOG_LINES: u16 = 100;
/// Stands for every grant in the revocation list: used when it is full.
const EVERY_GRANT: &str = "*";
const CHECK_TIMEOUT: Duration = Duration::from_secs(5);
/// 9999-01-01T00:00:00Z.
const FOREVER: i64 = 253_370_764_800;
const SHELL_GRACE: Duration = Duration::from_secs(5);
/// How long after its limit a command may still be dying on the host.
const SHELL_STOP_MARGIN_S: i64 = 3;
const SHELL_TRAILER: &[u8] = b"\0thermoctl-shell-exit=";

/// The locally provisioned verification key (base64url of the 32 raw bytes).
/// `None`, maintenance stays off, for a missing or unusable key.
pub fn load_public_key(path: &Path) -> Result<Option<VerifyingKey>, StateError> {
    let Some(bytes) = safe_io::read_bytes_safe(path, 256)? else {
        return Ok(None);
    };
    let Some(text) = String::from_utf8(bytes).ok().filter(|text| text.is_ascii()) else {
        return Ok(None);
    };
    let Ok(raw) = decode_signature(pytext::strip(&text)) else {
        return Ok(None);
    };
    let Ok(raw) = <[u8; 32]>::try_from(raw) else {
        return Ok(None);
    };
    // All zero and the identity point are the obviously degenerate encodings.
    let mut identity = [0; 32];
    identity[0] = 1;
    if raw == [0; 32] || raw == identity {
        return Ok(None);
    }
    Ok(VerifyingKey::from_bytes(&raw).ok())
}

/// `POST /v1/maintenance/results`. Not retried: the caller behind it has its own
/// timeout.
pub fn report_result(client: &Client, result: &MaintenanceResult) {
    let outcome = serde_json::to_string(result)
        .map_err(|error| error.to_string())
        .and_then(|body| {
            client
                .send(Request::post("/v1/maintenance/results").json(body))
                .map_err(|error| error.to_string())
        })
        .and_then(|response| match response.status {
            200..300 => Ok(()),
            status => Err(format!("answered {status}")),
        });
    if let Err(error) = outcome {
        warning!(
            "Maintenance result {} not delivered ({error}).",
            result.request_id
        );
    }
}

/// Where the tools read from.
#[derive(Debug, Clone)]
pub struct Sources {
    pub state_dir: PathBuf,
    pub agent_version: Option<String>,
    pub zigbee_snapshot_path: Option<PathBuf>,
    pub docker_socket: PathBuf,
    pub shell_socket: PathBuf,
    pub sys_class_net: PathBuf,
    pub resolv_conf: PathBuf,
    pub proc_route: PathBuf,
    pub proc_dir: PathBuf,
    pub thermal_path: PathBuf,
    pub throttled_path: PathBuf,
    pub rtc_path: PathBuf,
    pub fleet_host: Option<String>,
    pub fleet_port: u16,
    pub trust: Trust,
    /// `None`: no thermoctl configured, both probe tools answer `tool_failed`.
    pub probe: Option<ProbeClient>,
}

impl Sources {
    pub fn new(state_dir: PathBuf) -> Self {
        Self {
            state_dir,
            agent_version: None,
            zigbee_snapshot_path: None,
            docker_socket: crate::docker::DEFAULT_DOCKER_SOCKET.into(),
            shell_socket: DEFAULT_SHELL_SOCKET.into(),
            sys_class_net: "/sys/class/net".into(),
            resolv_conf: "/etc/resolv.conf".into(),
            proc_route: "/proc/net/route".into(),
            proc_dir: "/proc".into(),
            thermal_path: "/sys/class/thermal/thermal_zone0/temp".into(),
            throttled_path: "/sys/devices/platform/soc/soc:firmware/get_throttled".into(),
            rtc_path: "/dev/rtc0".into(),
            fleet_host: None,
            fleet_port: 443,
            trust: Trust::System,
            probe: None,
        }
    }
}

/// Request and grant ids with the time until which they are remembered.
type Entries = Vec<(String, i128)>;

struct State {
    seen: Entries,
    revoked: Entries,
}

fn remember(entries: &mut Entries, id: &str, until: i128) {
    match entries.iter_mut().find(|(known, _)| known == id) {
        Some(entry) => entry.1 = until,
        None => entries.push((id.to_owned(), until)),
    }
}

/// Never forgets one: with the list full, every grant counts as revoked for as
/// long as this one would have been kept.
fn remember_revocation(revoked: &mut Entries, grant_id: &str, until: i128) {
    let full = !contains(revoked, grant_id) && revoked.len() >= MAX_ENTRIES;
    let id = if full { EVERY_GRANT } else { grant_id };
    let kept = revoked
        .iter()
        .find(|(known, _)| known == id)
        .map_or(until, |(_, known)| until.max(*known));
    remember(revoked, id, kept);
}

fn contains(entries: &Entries, id: &str) -> bool {
    entries.iter().any(|(known, _)| known == id)
}

fn micros(seconds: i64) -> i128 {
    i128::from(seconds) * 1_000_000
}

/// Microseconds since the epoch; `None` without an offset.
fn instant(at: &DateTime) -> Option<i128> {
    at.instant().map(|at| i128::from(at.as_microsecond()))
}

/// A reader that failed; reported to fleet by code only.
struct ToolFailed(String);

impl<E: std::fmt::Display> From<E> for ToolFailed {
    fn from(error: E) -> Self {
        Self(error.to_string())
    }
}

pub struct Executor {
    apartment_id: String,
    public_key: Option<VerifyingKey>,
    state_path: PathBuf,
    local_log_path: PathBuf,
    pub sources: Sources,
    pub now: Box<dyn Fn() -> Timestamp + Send>,
    /// Answers of the last requests: one delivered again because the upload
    /// failed gets its answer again instead of `duplicate`.
    recent: Vec<(String, MaintenanceResult)>,
    /// Revocations that could not be written yet: they count all the same and
    /// are written with the next change of the file.
    unsaved: Entries,
}

impl Executor {
    pub fn new(
        apartment_id: String,
        public_key: Option<VerifyingKey>,
        state_path: PathBuf,
        local_log_path: PathBuf,
        sources: Sources,
    ) -> Self {
        Self {
            apartment_id,
            public_key,
            state_path,
            local_log_path,
            sources,
            now: Box::new(Timestamp::now),
            recent: Vec::new(),
            unsaved: Vec::new(),
        }
    }

    /// `None`, refuse everything, for an unreadable, unsafe or corrupt file.
    fn load_state(&self, now: i128) -> Option<State> {
        let Some(raw) = safe_io::read_bytes_safe(&self.state_path, STATE_MAX_BYTES).ok()? else {
            return Some(State {
                seen: Vec::new(),
                revoked: Vec::new(),
            });
        };
        if raw.len() > STATE_MAX_BYTES {
            return None;
        }
        let data: Value = serde_json::from_slice(&raw).ok()?;
        let entries = |name: &str| -> Option<Entries> {
            let mut found = Vec::new();
            for (id, until) in data.get(name)?.as_object()? {
                let until: DateTime = serde_json::from_value(until.clone()).ok()?;
                found.push((id.clone(), instant(&until)?));
            }
            // Expired entries are dropped; nothing is ever dropped by count.
            found.retain(|(_, until)| *until > now);
            Some(found)
        };
        Some(State {
            seen: entries("seen")?,
            revoked: entries("revoked")?,
        })
    }

    fn save_state(&self, state: &State) -> bool {
        let table = |entries: &Entries| -> Option<Value> {
            entries
                .iter()
                .map(|(id, until)| {
                    let at = Timestamp::from_microsecond(i64::try_from(*until).ok()?).ok()?;
                    Some((id.clone(), Value::String(pytext::isoformat(at))))
                })
                .collect::<Option<Map<_, _>>>()
                .map(Value::Object)
        };
        let written = (|| -> Option<()> {
            let body = serde_json::json!({
                "seen": table(&state.seen)?,
                "revoked": table(&state.revoked)?,
            });
            let body = pytext::json_dumps(&body).ok()?;
            std::fs::create_dir_all(self.state_path.parent()?).ok()?;
            safe_io::write_bytes_safe(&self.state_path, body.as_bytes(), 0o600).ok()
        })();
        if written.is_none() {
            warning!("Maintenance state not writable.");
        }
        written.is_some()
    }

    fn log(&self, message: &str) -> bool {
        info!("{message}");
        // One entry stays one line, whatever a name contains.
        let message: String = message
            .chars()
            .map(|c| if c.is_control() { '?' } else { c })
            .collect();
        let line = format!(
            "{} wartung: {message}\n",
            pytext::isoformat(Timestamp::now())
        );
        self.local_log_path
            .parent()
            .is_some_and(|parent| std::fs::create_dir_all(parent).is_ok())
            && safe_io::append_bytes_safe(&self.local_log_path, line.as_bytes()).unwrap_or(false)
    }

    fn reject(
        &self,
        request: &MaintenanceRequest,
        reason: RejectionReason,
        grant_id: Option<&str>,
    ) -> MaintenanceResult {
        self.log(&format!(
            "abgelehnt id={} werkzeug={} freigabe={} grund={}",
            request.request_id,
            request.tool.map_or("None", MaintenanceTool::as_str),
            grant_id.unwrap_or("None"),
            reason.as_str(),
        ));
        MaintenanceResult {
            request_id: request.request_id.clone(),
            ok: false,
            tool: request.tool,
            rejection: Some(reason),
            output: None,
        }
    }

    pub fn handle(&mut self, request: &MaintenanceRequest) -> MaintenanceResult {
        let result = self.decide(request);
        if request.revoke_grant_id.is_some() && !result.ok {
            return result; // the fleet sends it again
        }
        match self
            .recent
            .iter_mut()
            .find(|(id, _)| *id == request.request_id)
        {
            Some(entry) => entry.1 = result.clone(),
            None => self
                .recent
                .push((request.request_id.clone(), result.clone())),
        }
        let excess = self.recent.len().saturating_sub(RECENT_RESULTS);
        self.recent.drain(..excess);
        result
    }

    fn answered(&self, request_id: &str) -> Option<MaintenanceResult> {
        self.recent
            .iter()
            .find(|(id, _)| id == request_id)
            .map(|(_, result)| result.clone())
    }

    fn decide(&mut self, request: &MaintenanceRequest) -> MaintenanceResult {
        let now = i128::from((self.now)().as_microsecond());
        let plausible = now >= micros(EARLIEST_PLAUSIBLE_TIME);
        // With an implausible clock no expiry can be computed: keep it for good.
        let kept_until = if plausible {
            let kept = MAX_GRANT_DURATION + GRANT_CLOCK_SKEW;
            now + i128::from(kept.as_secs()) * 1_000_000
        } else {
            micros(FOREVER)
        };
        if let Some(grant_id) = &request.revoke_grant_id {
            if let Some(answer) = self.answered(&request.request_id) {
                return answer;
            }
            remember_revocation(&mut self.unsaved, grant_id, kept_until);
        }
        let (Some(key), Some(mut state)) = (self.public_key, self.load_state(now)) else {
            return self.reject(request, RejectionReason::NotConfigured, None);
        };
        for (grant_id, until) in &self.unsaved {
            remember_revocation(&mut state.revoked, grant_id, *until);
        }
        if plausible {
            // Kept for good because of the clock: it can be bounded now.
            for (_, until) in &mut state.revoked {
                if *until == micros(FOREVER) {
                    *until = kept_until;
                }
            }
        }

        if let Some(grant_id) = &request.revoke_grant_id {
            if !self.save_state(&state) {
                return self.reject(request, RejectionReason::NotConfigured, None);
            }
            self.unsaved.clear();
            self.log(&format!(
                "widerrufen freigabe={grant_id} id={}",
                request.request_id
            ));
            return MaintenanceResult {
                request_id: request.request_id.clone(),
                ok: true,
                tool: None,
                rejection: None,
                output: None,
            };
        }

        if contains(&state.seen, &request.request_id) {
            return self
                .answered(&request.request_id)
                .unwrap_or_else(|| self.reject(request, RejectionReason::Duplicate, None));
        }
        let Some(expires_at) = instant(&request.expires_at) else {
            return self.reject(request, RejectionReason::RequestExpired, None);
        };
        // A request lives two minutes; one that claims far more would only fill the list.
        let longest = MAINTENANCE_REQUEST_EXPIRY + GRANT_CLOCK_SKEW;
        let latest = now + i128::from(longest.as_secs()) * 1_000_000;
        if expires_at <= now || (plausible && expires_at > latest) {
            return self.reject(request, RejectionReason::RequestExpired, None);
        }
        if state.seen.len() >= MAX_ENTRIES || contains(&state.revoked, EVERY_GRANT) {
            return self.reject(request, RejectionReason::NotConfigured, None);
        }
        remember(&mut state.seen, &request.request_id, expires_at);
        if !self.save_state(&state) {
            return self.reject(request, RejectionReason::NotConfigured, None);
        }
        self.unsaved.clear();

        // The model guarantees both for a call.
        let (Some(signed), Some(tool)) = (&request.grant, request.tool) else {
            return self.reject(request, RejectionReason::BadSignature, None);
        };
        let grant = decode_signature(&signed.signature)
            .ok()
            .and_then(|raw| Signature::from_slice(&raw).ok())
            .filter(|signature| {
                key.verify_strict(&grant_signing_message(&signed.payload), signature)
                    .is_ok()
            })
            .and_then(|_| signed.grant().ok())
            .filter(|grant| grant.validate().is_ok());
        let Some(grant) = grant else {
            return self.reject(request, RejectionReason::BadSignature, None);
        };
        let grant_id = Some(grant.grant_id.as_str());

        // An unreadable time cannot pass the model; treat it as expired.
        let (Some(not_before), Some(ends)) =
            (instant(&grant.not_before), instant(&grant.expires_at))
        else {
            return self.reject(request, RejectionReason::Expired, grant_id);
        };
        if let Some(reason) =
            self.check_grant(&grant, tool, now, (not_before, ends), &state.revoked)
        {
            return self.reject(request, reason, grant_id);
        }

        let class = tool.class();
        let shell_seconds = (ends - now) / 1_000_000 - i128::from(SHELL_STOP_MARGIN_S);
        if class == ToolClass::Shell && shell_seconds < 1 {
            return self.reject(request, RejectionReason::Expired, grant_id);
        }
        let mut details = request
            .command
            .as_ref()
            .and_then(|command| serde_json::to_string(command).ok())
            .map(|command| format!(" befehl={command}"))
            .unwrap_or_default();
        if let Some(output) = request.output {
            details = format!(" ausgang={output}");
        }
        let logged = self.log(&format!(
            "werkzeug={} id={} freigabe={} person={}{details}",
            tool.as_str(),
            request.request_id,
            grant.grant_id,
            grant.person,
        ));
        if class != ToolClass::See && !logged {
            return self.reject(request, RejectionReason::NoLocalLog, grant_id);
        }

        let output = if let Some(command) = &request.command {
            let limit = shell_seconds.clamp(1, i128::from(SHELL_COMMAND_TIMEOUT_S));
            self.shell(&request.request_id, command, limit as u64)
        } else if let Some(output) = request.output {
            self.control_probe(&request.request_id, output, &grant)
                .map(MaintenanceOutput::ControlProbe)
        } else {
            self.run(tool, request.lines)
        };
        let output = output.and_then(|output| {
            output.validate()?;
            Ok(output)
        });
        match output {
            Ok(output) => MaintenanceResult {
                request_id: request.request_id.clone(),
                ok: true,
                tool: Some(tool),
                rejection: None,
                output: Some(output),
            },
            Err(ToolFailed(error)) => {
                warning!("Maintenance tool {} failed: {error}", tool.as_str());
                self.reject(request, RejectionReason::ToolFailed, grant_id)
            }
        }
    }

    fn check_grant(
        &self,
        grant: &MaintenanceGrant,
        tool: MaintenanceTool,
        now: i128,
        (not_before, ends): (i128, i128),
        revoked: &Entries,
    ) -> Option<RejectionReason> {
        let skew = i128::from(GRANT_CLOCK_SKEW.as_secs()) * 1_000_000;
        Some(if grant.apartment_id != self.apartment_id {
            RejectionReason::WrongGateway
        } else if now < micros(EARLIEST_PLAUSIBLE_TIME) {
            RejectionReason::ClockImplausible
        } else if now < not_before - skew {
            RejectionReason::NotYetValid
        } else if now >= ends {
            RejectionReason::Expired
        } else if contains(revoked, &grant.grant_id) {
            RejectionReason::Revoked
        } else if !grant.classes.contains(&tool.class()) {
            RejectionReason::ClassNotGranted
        } else {
            return None;
        })
    }

    fn shell(
        &self,
        request_id: &str,
        command: &str,
        timeout_s: u64,
    ) -> Result<MaintenanceOutput, ToolFailed> {
        let output = run_shell(&self.sources.shell_socket, command, timeout_s)?;
        let code = output
            .exit_code
            .map_or_else(|| "zeitueberschreitung".to_owned(), |code| code.to_string());
        // Command and exit code are the audit; the output is never written down.
        self.log(&format!(
            "shell-ende id={request_id} rueckgabe={code} dauer_ms={}",
            output.duration_ms
        ));
        Ok(MaintenanceOutput::Shell(output))
    }

    fn probe(&self) -> Result<&ProbeClient, ToolFailed> {
        self.sources
            .probe
            .as_ref()
            .ok_or_else(|| ToolFailed("no thermoctl configured for the control probe".into()))
    }

    fn control_probe(
        &self,
        request_id: &str,
        output: u32,
        grant: &MaintenanceGrant,
    ) -> Result<ControlProbeOutput, ToolFailed> {
        let answer = self
            .probe()?
            .start(output, &grant.person, &grant.grant_id)
            .map_err(|error| ToolFailed(error.0))?;
        self.log(&format!(
            "stellprobe-ende id={request_id} ausgang={output} angenommen={} grund={}",
            if answer.accepted { "ja" } else { "nein" },
            answer.rejection.map_or("-", |reason| reason.as_str()),
        ));
        Ok(answer)
    }

    fn run(
        &self,
        tool: MaintenanceTool,
        lines: Option<u16>,
    ) -> Result<MaintenanceOutput, ToolFailed> {
        Ok(match tool {
            MaintenanceTool::SystemStatus => MaintenanceOutput::SystemStatus(self.system_status()?),
            MaintenanceTool::Services => MaintenanceOutput::Services(self.services()),
            MaintenanceTool::Network => MaintenanceOutput::Network(self.network()?),
            MaintenanceTool::Zigbee => MaintenanceOutput::Zigbee(self.zigbee()),
            MaintenanceTool::Logs => {
                MaintenanceOutput::Logs(self.logs(lines.unwrap_or(DEFAULT_LOG_LINES))?)
            }
            MaintenanceTool::ConnectivityCheck => {
                MaintenanceOutput::Check(self.connectivity_check())
            }
            MaintenanceTool::ControlProbeStatus => MaintenanceOutput::ControlProbeStatus(
                self.probe()?
                    .status()
                    .map_err(|error| ToolFailed(error.0))?,
            ),
            MaintenanceTool::SelfTest => MaintenanceOutput::Check(self.self_test()),
            // Both carry their argument and are dispatched before this.
            MaintenanceTool::Shell | MaintenanceTool::ControlProbe => {
                return Err(ToolFailed("tool without its argument".into()));
            }
        })
    }

    fn system_status(&self) -> Result<SystemStatusOutput, ToolFailed> {
        let sources = &self.sources;
        let now = (self.now)();
        let uptime = read_text(&sources.proc_dir.join("uptime"))?;
        let load = read_text(&sources.proc_dir.join("loadavg"))?;
        let meminfo = read_text(&sources.proc_dir.join("meminfo"))?.unwrap_or_default();
        let memory = |wanted: &str| {
            pytext::splitlines(&meminfo)
                .into_iter()
                .filter_map(|line| line.split_once(':'))
                .filter(|(key, _)| *key == wanted)
                .filter_map(|(_, rest)| rest.split_whitespace().next())
                .filter(|part| part.bytes().all(|b| b.is_ascii_digit()))
                .filter_map(|part| part.parse::<u64>().ok()?.checked_mul(1024))
                .next_back()
        };
        let disk = rustix::fs::statvfs(&sources.state_dir).ok();
        let thermal = read_text(&sources.thermal_path)?.filter(|text| !text.is_empty());
        let throttled = read_text(&sources.throttled_path)?.filter(|text| !text.is_empty());
        let first_number = |text: Option<String>| -> Result<Option<f64>, ToolFailed> {
            let Some(text) = text.filter(|text| !text.is_empty()) else {
                return Ok(None);
            };
            text.split_whitespace()
                .next()
                .and_then(pytext::float)
                .filter(|number| number.is_finite())
                .map(Some)
                .ok_or_else(|| ToolFailed("not a number in /proc".into()))
        };
        let uptime_s = match first_number(uptime)? {
            Some(seconds) if seconds <= -1.0 => return Err(ToolFailed("negative uptime".into())),
            seconds => seconds.map(|seconds| seconds as u64),
        };
        Ok(SystemStatusOutput {
            kind: Default::default(),
            agent_version: sources.agent_version.clone(),
            clock_utc: DateTime::utc(now).ok_or_else(|| ToolFailed("clock".into()))?,
            clock_plausible: now.as_second() >= EARLIEST_PLAUSIBLE_TIME,
            rtc_present: sources.rtc_path.exists(),
            uptime_s,
            load_1m: first_number(load)?,
            memory_total_bytes: memory("MemTotal"),
            memory_available_bytes: memory("MemAvailable"),
            disk_total_bytes: disk
                .as_ref()
                .map(|disk| disk.f_blocks.saturating_mul(disk.f_frsize)),
            disk_free_bytes: disk
                .as_ref()
                .map(|disk| disk.f_bavail.saturating_mul(disk.f_frsize)),
            soc_temperature_c: thermal
                .map(|text| {
                    pytext::integer(&text)
                        .map(|value| value as f64 / 1000.0)
                        .ok_or_else(|| ToolFailed("unreadable temperature".into()))
                })
                .transpose()?,
            throttled_flags: throttled
                .map(|text| {
                    let value = text.split_once('=').map_or("", |(_, value)| value);
                    let value = pytext::strip(value);
                    let digits = value
                        .strip_prefix("0x")
                        .or_else(|| value.strip_prefix("0X"))
                        .unwrap_or(value);
                    u64::from_str_radix(digits, 16)
                })
                .transpose()?,
        })
    }

    fn services(&self) -> ServicesOutput {
        let docker = Docker::new(&self.sources.docker_socket).ok();
        let services = SERVICE_NAMES
            .iter()
            .map(|&name| {
                // The service name is the container name asked for, as in Python;
                // the agent's own container is called differently.
                let raw = docker
                    .as_ref()
                    .and_then(|docker| docker.container_state(name.as_str()).ok());
                let Some(raw) = raw else {
                    return ServiceState {
                        name,
                        present: false,
                        status: None,
                        health: None,
                        restart_count: None,
                        image_digest: None,
                    };
                };
                let health = match raw["health"].as_str() {
                    Some("") => Some("none"),
                    Some(other) => Some(other),
                    None => raw["health"].is_null().then_some("none"),
                };
                ServiceState {
                    name,
                    present: true,
                    status: raw["status"].as_str().and_then(known::<ContainerStatus>),
                    health: health.and_then(known::<HealthStatus>),
                    restart_count: raw["restart_count"].as_u64(),
                    image_digest: raw["image"]
                        .as_str()
                        .filter(|image| image.starts_with("sha256:") && image.len() == 71)
                        .map(str::to_owned),
                }
            })
            .collect();
        ServicesOutput {
            kind: Default::default(),
            services,
        }
    }

    fn network(&self) -> Result<NetworkOutput, ToolFailed> {
        let sources = &self.sources;
        let mut names: Vec<String> = std::fs::read_dir(&sources.sys_class_net)
            .map(|entries| {
                entries
                    .filter_map(Result::ok)
                    .map(|entry| entry.file_name().to_string_lossy().into_owned())
                    .collect()
            })
            .unwrap_or_default();
        names.sort();
        let mut interfaces = Vec::new();
        for name in names {
            if name == "lo" || interfaces.len() >= 16 {
                continue;
            }
            let starts = |prefixes: &[&str]| prefixes.iter().any(|p| name.starts_with(p));
            let kind = if starts(&["eth", "en"]) {
                InterfaceKind::Ethernet
            } else if starts(&["wlan", "wl"]) {
                InterfaceKind::Wifi
            } else if starts(&["wg"]) {
                InterfaceKind::Wireguard
            } else if starts(&["wwan", "ppp", "usb", "rmnet"]) {
                InterfaceKind::Mobile
            } else {
                InterfaceKind::Other
            };
            let state = read_text(&sources.sys_class_net.join(&name).join("operstate"))?
                .unwrap_or_default();
            let state = pytext::strip(&state);
            // WireGuard reports "unknown" while it is up.
            let up = state == "up" || (kind == InterfaceKind::Wireguard && state == "unknown");
            interfaces.push(NetworkInterface { kind, up });
        }
        let default_route = read_text(&sources.proc_route)?.map(|route| {
            pytext::splitlines(&route)
                .into_iter()
                .skip(1)
                .any(|line| line.split_whitespace().nth(1) == Some("00000000"))
        });
        // Often a link (systemd-resolved): read the file it points to.
        let resolv_conf = std::fs::canonicalize(&sources.resolv_conf)
            .unwrap_or_else(|_| sources.resolv_conf.clone());
        let dns_servers = read_text(&resolv_conf)?.map(|resolv| {
            let found = pytext::splitlines(&resolv)
                .into_iter()
                .filter(|line| line.starts_with("nameserver"))
                .count();
            found.min(16) as u8
        });
        Ok(NetworkOutput {
            kind: Default::default(),
            interfaces,
            default_route,
            dns_servers,
        })
    }

    fn zigbee(&self) -> ZigbeeOutput {
        let snapshot = self
            .sources
            .zigbee_snapshot_path
            .as_deref()
            .and_then(zigbee_report::read_snapshot);
        let Some(snapshot) = snapshot else {
            return ZigbeeOutput {
                kind: Default::default(),
                snapshot_taken_at: None,
                coordinator_present: false,
                routers: 0,
                end_devices: 0,
                weak_links: 0,
                nodes: Vec::new(),
            };
        };
        let nodes: Vec<ZigbeeNode> = snapshot
            .nodes
            .iter()
            .zip(0..)
            .filter_map(|(node, number)| {
                Some(ZigbeeNode {
                    number,
                    role: known::<ZigbeeRole>(node.role.as_str())?,
                    depth: node.depth.map(Into::into),
                    lqi: node.lqi,
                })
            })
            .collect();
        let count = |role| nodes.iter().filter(|node| node.role == role).count() as u64;
        ZigbeeOutput {
            kind: Default::default(),
            coordinator_present: count(ZigbeeRole::Coordinator) > 0,
            routers: count(ZigbeeRole::Router),
            end_devices: count(ZigbeeRole::EndDevice),
            weak_links: snapshot
                .links
                .iter()
                .filter(|link| link.lqi < WEAK_BELOW)
                .count() as u64,
            snapshot_taken_at: Some(snapshot.taken_at),
            nodes,
        }
    }

    fn logs(&self, lines: u16) -> Result<LogsOutput, ToolFailed> {
        let docker = Docker::new(&self.sources.docker_socket)?;
        let raw = docker.log_lines("thermoctl", lines.min(MAX_LOG_LINES))?;
        let filtered = filter_log_lines(&raw);
        let skipped = filtered.lines.len().saturating_sub(MAX_LOG_LINES.into());
        Ok(LogsOutput {
            kind: Default::default(),
            source: LogSource::Thermoctl,
            lines: filtered
                .lines
                .iter()
                .skip(skipped)
                .map(|line| line.chars().take(MAX_LOG_LINE_LENGTH).collect())
                .collect(),
            dropped_lines: filtered.dropped,
        })
    }

    /// DNS, TCP and TLS towards fleet, each reported by code only.
    fn connectivity_check(&self) -> CheckOutput {
        let sources = &self.sources;
        let mut checks = Vec::new();
        let mut check = |name, start: Instant, error: Option<CheckError>| {
            checks.push(CheckItem {
                name,
                ok: error.is_none(),
                duration_ms: error.is_none().then(|| elapsed_ms(start)),
                error,
            });
            error.is_none()
        };
        let done = |checks| CheckOutput {
            kind: CheckKind::ConnectivityCheck,
            checks,
        };
        let start = Instant::now();
        let Some(host) = sources.fleet_host.clone() else {
            check(CheckName::FleetDns, start, Some(CheckError::Failed));
            return done(checks);
        };
        // The resolver has no timeout of its own: abandon its thread.
        let (sender, receiver) = mpsc::channel();
        let target = (host.clone(), sources.fleet_port);
        let resolver = thread::Builder::new().spawn(move || {
            let found = (target.0.as_str(), target.1)
                .to_socket_addrs()
                .ok()
                .and_then(|mut addresses| addresses.next());
            // The receiver may have given up.
            let _ = sender.send(found);
        });
        let address = resolver
            .ok()
            .and_then(|_| receiver.recv_timeout(CHECK_TIMEOUT).ok().flatten());
        let failed = address.is_none().then_some(CheckError::Dns);
        check(CheckName::FleetDns, start, failed);
        let Some(address) = address else {
            return done(checks);
        };
        let start = Instant::now();
        let stream = TcpStream::connect_timeout(&address, CHECK_TIMEOUT);
        let error = stream.as_ref().err().map(|error| match error.kind() {
            std::io::ErrorKind::TimedOut => CheckError::Timeout,
            std::io::ErrorKind::ConnectionRefused => CheckError::Refused,
            _ => CheckError::Unreachable,
        });
        check(CheckName::FleetTcp, start, error);
        let Ok(stream) = stream else {
            return done(checks);
        };
        let start = Instant::now();
        let handshake = http::handshake(stream, &host, &sources.trust, CHECK_TIMEOUT);
        check(
            CheckName::FleetTls,
            start,
            handshake.is_err().then_some(CheckError::Tls),
        );
        done(checks)
    }

    fn self_test(&self) -> CheckOutput {
        let probe = self.sources.state_dir.join(".maintenance-self-test");
        let writable = safe_io::write_bytes_safe(&probe, b"ok", 0o600).is_ok()
            && std::fs::remove_file(&probe).is_ok();
        let docker = std::fs::metadata(&self.sources.docker_socket)
            .is_ok_and(|found| found.file_type().is_socket());
        let items = [
            (CheckName::StateDirWritable, writable),
            (CheckName::LocalLogWritable, self.log("selbsttest")),
            (
                CheckName::ClockPlausible,
                (self.now)().as_second() >= EARLIEST_PLAUSIBLE_TIME,
            ),
            (CheckName::DockerSocket, docker),
            (CheckName::MaintenanceKeyPresent, self.public_key.is_some()),
        ];
        CheckOutput {
            kind: CheckKind::SelfTest,
            checks: items
                .into_iter()
                .map(|(name, ok)| CheckItem {
                    name,
                    ok,
                    duration_ms: None,
                    error: None,
                })
                .collect(),
        }
    }
}

fn read_text(path: &Path) -> Result<Option<String>, ToolFailed> {
    Ok(safe_io::read_bytes_safe(path, 64 * 1024)?
        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned()))
}

/// The value of a closed enum, if `text` is one of its members.
fn known<T: DeserializeOwned>(text: &str) -> Option<T> {
    serde_json::from_value(Value::String(text.to_owned())).ok()
}

fn elapsed_ms(start: Instant) -> u64 {
    u64::try_from(start.elapsed().as_millis()).unwrap_or(u64::MAX)
}

/// Hands one command to the runner on the host (account `thermoctl-wartung`) and
/// reads its answer: output, a NUL and the exit code. The trailer counts only as
/// the very last bytes of a stream the runner closed before the deadline.
pub fn run_shell(socket: &Path, command: &str, timeout_s: u64) -> std::io::Result<ShellOutput> {
    let start = Instant::now();
    let deadline = start + Duration::from_secs(timeout_s) + SHELL_GRACE;
    let mut connection = connect_within(socket, SHELL_GRACE)?;
    write_within(
        &mut connection,
        format!("{timeout_s}\n{command}\n").as_bytes(),
        SHELL_GRACE,
    )?;
    connection.shutdown(Shutdown::Write)?;
    let longest = MAX_SHELL_OUTPUT_BYTES + SHELL_TRAILER.len() + "255\n".len();
    let mut received = Vec::new();
    let mut chunk = vec![0; 65536];
    let mut ended = false;
    while received.len() <= longest {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        // macOS refuses the option once the peer has closed; then `read` cannot block either.
        match connection.set_read_timeout(Some(remaining)) {
            Err(error) if error.kind() != std::io::ErrorKind::InvalidInput => return Err(error),
            _ => {}
        }
        match connection.read(&mut chunk) {
            Ok(0) => {
                ended = true;
                break;
            }
            Ok(count) => received.extend_from_slice(chunk.get(..count).unwrap_or_default()),
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
            Err(error)
                if matches!(
                    error.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) =>
            {
                break;
            }
            Err(error) => return Err(error),
        }
    }
    let duration_ms = elapsed_ms(start);
    let trailer = ended.then(|| exit_trailer(&received)).flatten();
    let mut body = received.as_slice();
    let mut exit_code = None;
    if let Some((at, code)) = trailer {
        exit_code = Some(code);
        body = body.get(..at).unwrap_or_default();
    }
    let body = body.get(..MAX_SHELL_OUTPUT_BYTES).unwrap_or(body);
    // 124/137: `timeout` stopped the command (TERM, then KILL).
    let timed_out = exit_code.is_none_or(|code| {
        (code == 124 || code == 137) && duration_ms >= timeout_s.saturating_mul(1000)
    });
    Ok(ShellOutput {
        kind: Default::default(),
        exit_code,
        timed_out,
        truncated: body.len() >= MAX_SHELL_OUTPUT_BYTES,
        duration_ms,
        output: String::from_utf8_lossy(body).replace('\0', ""),
    })
}

/// `connect` has no timeout of its own and waits while the runner's queue is
/// full: abandon its thread. Nothing is ever written on a late connection.
fn connect_within(socket: &Path, limit: Duration) -> std::io::Result<UnixStream> {
    let (sender, receiver) = mpsc::channel();
    let path = socket.to_owned();
    thread::Builder::new().spawn(move || {
        // The receiver may have given up.
        let _ = sender.send(UnixStream::connect(path));
    })?;
    receiver
        .recv_timeout(limit)
        .map_err(|_| std::io::Error::from(std::io::ErrorKind::TimedOut))?
}

/// `write_all` under one limit for all of it, as Python's `sendall` has it; the
/// socket's own timeout starts again with every partial write.
fn write_within(
    connection: &mut UnixStream,
    mut data: &[u8],
    limit: Duration,
) -> std::io::Result<()> {
    let deadline = Instant::now() + limit;
    while !data.is_empty() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        connection.set_write_timeout(Some(remaining))?;
        match connection.write(data) {
            Ok(0) => return Err(std::io::ErrorKind::WriteZero.into()),
            Ok(count) => data = data.get(count..).unwrap_or_default(),
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {}
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

/// Where the trailer starts and the exit code it names.
fn exit_trailer(stream: &[u8]) -> Option<(usize, u8)> {
    let rest = stream.strip_suffix(b"\n")?;
    let at = rest
        .windows(SHELL_TRAILER.len())
        .rposition(|window| window == SHELL_TRAILER)?;
    let digits = rest.get(at + SHELL_TRAILER.len()..)?;
    if !(1..=3).contains(&digits.len()) || !digits.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let code = std::str::from_utf8(digits).ok()?.parse().ok()?;
    Some((at, code))
}

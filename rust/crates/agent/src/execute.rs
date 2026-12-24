//! Running one stage-1 command (`execute_command` and its handlers in
//! `agent/loop.py`). Every check is here, on the device: id, at-most-once,
//! expiry, and each handler's own preconditions.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use fleet_protocol::commands::DEFAULT_FETCH_LOGS_LINES;
use fleet_protocol::{Command, CommandResult, CommandType, DateTime, LogExcerpt};
use jiff::Timestamp;
use jiff::tz::TimeZone;

use crate::backup::{self, BackupConfig, BackupError, CycleError, UploadError};
use crate::docker::Docker;
use crate::heartbeat::HeartbeatReporter;
use crate::http::{Client, Request};
use crate::log_filter::filter_log_lines;
use crate::pytext;
use crate::safe_io::StateError;
use crate::state::{self, LOCAL_LOG_MAX_BYTES, is_valid_command_id};
use crate::sync::AgentLock;

const THERMOCTL_CONTAINER: &str = "thermoctl";
const RESTART_LOCK_TIMEOUT: Duration = Duration::from_secs(30);

const REPORT_NOW_NOT_CONFIGURED: &str =
    "Der Versand der Statusmeldung ist auf diesem Gerät nicht eingerichtet.";
const REPORT_NOW_NOT_DELIVERED: &str =
    "Die Statusmeldung wurde nicht zugestellt; sie wird nachgeliefert.";
const LOG_UPLOAD_FAILED: &str = "Das Protokoll ließ sich nicht hochladen.";
const LOG_UNREADABLE: &str = "Das Protokoll der Heizungssteuerung ließ sich nicht lesen.";
const LOG_NO_FLEET: &str = "Protokoll nicht abgerufen: Auf der Basisstation ist die Verbindung zu \
                            Fleet nicht eingerichtet.";
const KEYS_MISSING: &str = " Auf der Basisstation fehlen die Schlüssel zum Verschlüsseln.";
const RETRY: &str = "Bitte noch einmal versuchen.";
const COMMAND_EXPIRED: &str = "Der Auftrag kam zu spät an und wurde nicht mehr ausgeführt. \
                               Bitte noch einmal versuchen.";
const COMMAND_REJECTED: &str = "Die Basisstation hat den Auftrag nicht verstanden und nicht \
                                ausgeführt. Ihr Programm ist vermutlich veraltet und muss \
                                aktualisiert werden.";
const COMMAND_CRASHED: &str = "Der Auftrag ist auf der Basisstation unerwartet gescheitert. \
                               Bitte noch einmal versuchen.";
const BUNDLE_NO_BACKUP: &str =
    "Diagnosepaket abgelehnt: Auf der Basisstation ist keine Sicherung eingerichtet.";
const BUNDLE_NO_FLEET: &str = "Diagnosepaket abgelehnt: Auf der Basisstation ist die Verbindung \
                               zu Fleet nicht eingerichtet.";
const BUNDLE_UPLOAD_FAILED: &str = "Das Diagnosepaket ließ sich nicht hochladen.";
const BUNDLE_UPLOADED: &str = "Diagnosepaket hochgeladen.";
const BACKUP_NOT_CONFIGURED: &str =
    "Sicherung abgelehnt: Auf der Basisstation ist keine Sicherung eingerichtet.";
const RESTART_UNKNOWN_STATE: &str = "Neustart abgelehnt: Der Stand der Basisstation ist \
                                     unbekannt, ein Neustart wäre nicht sicher.";
const RESTART_SWAP_PENDING: &str = "Neustart abgelehnt: Ein Programmwechsel ist noch nicht \
                                    abgeschlossen; ein Neustart jetzt würde ihn stören.";
const RESTART_BUSY: &str = "Neustart abgelehnt: Ein Programmwechsel oder eine Sicherung läuft \
                            noch (nach 30 s nicht beendet); ein Neustart jetzt würde sie \
                            unterbrechen.";

/// What a command may touch. Threads get their own copy with their own client.
#[derive(Clone)]
pub struct Context {
    pub watchdog_state_path: PathBuf,
    pub local_log_path: PathBuf,
    pub backup: Option<BackupConfig>,
    pub client: Option<Arc<Client>>,
    pub docker_socket: PathBuf,
    pub agent_lock: Arc<AgentLock>,
    /// `report_now`'s sender; `None` where no heartbeat is configured.
    pub heartbeat: Option<Arc<HeartbeatReporter>>,
}

impl Context {
    pub fn log(&self, message: &str) {
        state::append_local_log(&self.local_log_path, message, LOCAL_LOG_MAX_BYTES);
    }
}

/// `result` is `None` when there is nothing to report: a duplicate, or an id
/// that cannot be trusted.
#[derive(Debug, Default)]
pub struct Outcome {
    pub result: Option<CommandResult>,
    pub exit_after_report: bool,
}

struct Handled {
    successful: bool,
    text: Option<String>,
    exit_after_report: bool,
}

fn done(text: impl Into<String>) -> Handled {
    Handled {
        successful: true,
        text: Some(text.into()),
        exit_after_report: false,
    }
}

fn refused(text: impl Into<String>) -> Handled {
    Handled {
        successful: false,
        text: Some(text.into()),
        exit_after_report: false,
    }
}

fn command_name(command: CommandType) -> &'static str {
    match command {
        CommandType::ReportNow => "report_now",
        CommandType::FetchLogs => "fetch_logs",
        CommandType::BackupNow => "backup_now",
        CommandType::AgentRestart => "agent_restart",
        CommandType::DiagnosticBundle => "diagnostic_bundle",
    }
}

fn report_now(context: &Context) -> Handled {
    let Some(heartbeat) = &context.heartbeat else {
        return refused(REPORT_NOW_NOT_CONFIGURED);
    };
    let delivered = heartbeat.report().unwrap_or_else(|error| {
        warning!("report_now: building or sending the heartbeat failed: {error}");
        false
    });
    if delivered {
        Handled {
            successful: true,
            text: None,
            exit_after_report: false,
        }
    } else {
        refused(REPORT_NOW_NOT_DELIVERED)
    }
}

/// The only place that decides what leaves the device is the filter here.
fn fetch_logs(command: &Command, context: &Context) -> Handled {
    let Some(client) = &context.client else {
        return refused(LOG_NO_FLEET);
    };
    let wanted = command.lines.unwrap_or(DEFAULT_FETCH_LOGS_LINES);
    let raw = Docker::new(&context.docker_socket)
        .and_then(|docker| docker.log_lines(THERMOCTL_CONTAINER, wanted));
    let raw = match raw {
        Ok(raw) => raw,
        Err(error) => {
            warning!("Reading the log for command {} failed: {error}", command.id);
            return refused(LOG_UNREADABLE);
        }
    };
    let filtered = filter_log_lines(&raw);
    let count = filtered.lines.len();
    let Some(captured_at) = DateTime::utc(Timestamp::now()) else {
        return refused(COMMAND_CRASHED);
    };
    let excerpt = LogExcerpt {
        command_id: command.id.clone(),
        lines: filtered.lines,
        dropped_lines: filtered.dropped,
        source: THERMOCTL_CONTAINER.to_owned(),
        captured_at,
    };
    let Ok(body) = serde_json::to_string(&excerpt) else {
        return refused(COMMAND_CRASHED);
    };
    let target = format!("/v1/commands/{}/logs", command.id);
    match client.send(Request::post(&target).json(body)) {
        Ok(response) if response.status == 204 => done(if count == 1 {
            "1 Zeile übertragen.".to_owned()
        } else {
            format!("{count} Zeilen übertragen.")
        }),
        Ok(response) => {
            warning!(
                "Log upload for command {} was rejected: {}",
                command.id,
                response.status
            );
            refused(LOG_UPLOAD_FAILED)
        }
        Err(error) => {
            warning!(
                "Uploading the log for command {} failed: {error}",
                command.id
            );
            refused(LOG_UPLOAD_FAILED)
        }
    }
}

fn diagnostic_bundle(command: &Command, context: &Context) -> Handled {
    let Some(config) = &context.backup else {
        return refused(BUNDLE_NO_BACKUP);
    };
    let Some(client) = &context.client else {
        return refused(BUNDLE_NO_FLEET);
    };
    let artifact = Docker::new(&context.docker_socket)
        .map_err(|error| BackupError::Failed(error.to_string()))
        .and_then(|docker| {
            backup::create_diagnostic_bundle(
                config,
                Timestamp::now(),
                Some(&context.watchdog_state_path),
                &docker,
            )
        });
    let artifact = match artifact {
        Ok(artifact) => artifact,
        Err(error) => {
            warning!(
                "Diagnostic bundle for command {} failed: {error}",
                command.id
            );
            let reason = match error {
                BackupError::Recipients(_) => KEYS_MISSING,
                BackupError::Failed(_) => "",
            };
            return refused(format!(
                "Das Diagnosepaket ließ sich nicht erstellen.{reason}"
            ));
        }
    };
    match backup::upload_diagnostic_bundle(client, &command.id, &artifact) {
        Ok(_) => done(BUNDLE_UPLOADED),
        Err(error) => {
            warning!(
                "Uploading the bundle for command {} failed: {error}",
                command.id
            );
            refused(match error {
                UploadError::Http(_) => BUNDLE_UPLOAD_FAILED,
                UploadError::Invalid(_) => COMMAND_CRASHED,
            })
        }
    }
}

fn backup_now(context: &Context) -> Handled {
    let (Some(config), Some(client)) = (&context.backup, &context.client) else {
        return refused(BACKUP_NOT_CONFIGURED);
    };
    let _guard = context.agent_lock.lock();
    let now = Timestamp::now();
    let mut summaries = Vec::new();
    let (mut successful, mut retry, mut keys_missing) = (true, false, false);
    for (operational_data, label) in [(false, "Gerätekonfiguration"), (true, "Betriebsdaten")] {
        let outcome = backup::create_backup(
            operational_data,
            config,
            now,
            Some(&context.watchdog_state_path),
        )
        .map_err(CycleError::Create)
        .and_then(|artifact| backup::upload_backup(client, &artifact).map_err(CycleError::Upload));
        summaries.push(match outcome {
            Ok(_) => format!("{label}: gesichert."),
            Err(CycleError::Create(error)) => {
                warning!("Creating the backup {label} failed: {error}");
                (successful, retry) = (false, true);
                let reason = match error {
                    BackupError::Recipients(_) => {
                        keys_missing = true;
                        KEYS_MISSING
                    }
                    BackupError::Failed(_) => "",
                };
                format!("{label}: nicht gesichert.{reason}")
            }
            Err(CycleError::Upload(UploadError::Invalid(error))) => {
                warning!("Uploading the backup {label} failed: {error}");
                return refused(COMMAND_CRASHED);
            }
            Err(CycleError::Upload(error)) => {
                warning!("Uploading the backup {label} failed: {error}");
                (successful, retry) = (false, true);
                format!("{label}: nicht hochgeladen.")
            }
        });
    }
    // Retrying does not help while the keys are missing.
    if retry && !keys_missing {
        summaries.push(RETRY.to_owned());
    }
    Handled {
        successful,
        text: Some(summaries.join(" ")),
        exit_after_report: false,
    }
}

/// A self-stop is how the watchdog is told to swap, so no other restart may
/// look like one.
fn agent_restart(context: &Context) -> Handled {
    let Some((desired, proven)) = state::read_watchdog_state(&context.watchdog_state_path) else {
        return refused(RESTART_UNKNOWN_STATE);
    };
    if desired != proven {
        return refused(RESTART_SWAP_PENDING);
    }
    let Some(guard) = context.agent_lock.lock_within(RESTART_LOCK_TIMEOUT) else {
        return refused(RESTART_BUSY);
    };
    // Never released: nothing may start before the process is gone.
    std::mem::forget(guard);
    Handled {
        successful: true,
        text: None,
        exit_after_report: true,
    }
}

fn result(id: &str, successful: bool, duration_s: f64, text: Option<String>) -> CommandResult {
    CommandResult {
        id: id.to_owned(),
        successful,
        duration_s,
        error_text: text,
    }
}

fn reported(id: &str, text: &str) -> Outcome {
    Outcome {
        result: Some(result(id, false, 0.0, Some(text.to_owned()))),
        exit_after_report: false,
    }
}

/// A time without offset is read as UTC.
fn instant(time: &DateTime) -> Option<Timestamp> {
    time.instant().or_else(|| {
        time.local()
            .to_zoned(TimeZone::UTC)
            .ok()
            .map(|zoned| zoned.timestamp())
    })
}

fn iso(time: &DateTime) -> String {
    let text = time.to_string();
    match text.strip_suffix('Z') {
        Some(local) => format!("{local}+00:00"),
        None => text,
    }
}

/// Checks and runs one command. The id is recorded before the handler runs:
/// "at most once" is promised, "exactly once" cannot be.
pub fn execute_command(
    command: &Command,
    executed: &mut Vec<String>,
    context: &Context,
    executed_path: &Path,
    now: Timestamp,
) -> Result<Outcome, StateError> {
    let name = command_name(command.command);
    let id = &command.id;
    if !is_valid_command_id(id) {
        context.log(&format!(
            "command {name}: abgelehnt, ungültige id {}.",
            pytext::repr(id)
        ));
        return Ok(Outcome::default());
    }
    if executed.contains(id) {
        context.log(&format!(
            "command {name} id={id}: abgelehnt, bereits ausgeführt."
        ));
        return Ok(Outcome::default());
    }
    if instant(&command.expires_at).is_none_or(|expires| expires < now) {
        state::record_executed(executed, id, executed_path)?;
        context.log(&format!(
            "command {name} id={id}: abgelehnt, abgelaufen (expires_at={}).",
            iso(&command.expires_at)
        ));
        return Ok(reported(id, COMMAND_EXPIRED));
    }
    state::record_executed(executed, id, executed_path)?;

    let start = Instant::now();
    let handled = match command.command {
        CommandType::ReportNow => report_now(context),
        CommandType::FetchLogs => fetch_logs(command, context),
        CommandType::BackupNow => backup_now(context),
        CommandType::AgentRestart => agent_restart(context),
        CommandType::DiagnosticBundle => diagnostic_bundle(command, context),
    };
    let duration_s = start.elapsed().as_secs_f64();

    let successful = if handled.successful { "True" } else { "False" };
    let error = handled
        .text
        .as_ref()
        .map_or(String::new(), |text| format!(", error={text}"));
    context.log(&format!(
        "command {name} id={id}: ausgeführt, successful={successful}{error}."
    ));
    Ok(Outcome {
        result: Some(result(id, handled.successful, duration_s, handled.text)),
        exit_after_report: handled.exit_after_report,
    })
}

/// An event that is never executed: logged, and reported once if it has an id.
/// `reason` is text echoed from the cloud.
pub fn handle_rejected(
    id: Option<&str>,
    reason: &str,
    executed: &mut Vec<String>,
    context: &Context,
    executed_path: &Path,
) -> Result<Outcome, StateError> {
    let Some(id) = id else {
        context.log(&format!(
            "rejected command with no recoverable id: {reason}"
        ));
        return Ok(Outcome::default());
    };
    if !is_valid_command_id(id) {
        context.log(&format!(
            "rejected command with an invalid id {}: {reason}",
            pytext::repr(id)
        ));
        return Ok(Outcome::default());
    }
    if executed.iter().any(|known| known == id) {
        context.log(&format!(
            "command id={id}: abgelehnt (Wiederholung, bereits gemeldet): {reason}"
        ));
        return Ok(Outcome::default());
    }
    state::record_executed(executed, id, executed_path)?;
    context.log(&format!(
        "command id={id}: abgelehnt vor Ausführung: {reason}"
    ));
    Ok(reported(id, COMMAND_REJECTED))
}

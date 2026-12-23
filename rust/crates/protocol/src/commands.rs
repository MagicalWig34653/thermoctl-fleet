//! Commands and their results. The command list is closed.

use serde::{Deserialize, Serialize};

use crate::DateTime;
use crate::lax::lax;
use crate::model::{Validate, ValidationError, ensure, length, non_empty, range};

str_enum!(
    /// Stage-1 commands only. Adding one needs the project owner's approval.
    CommandType {
        ReportNow = "report_now",
        FetchLogs = "fetch_logs",
        BackupNow = "backup_now",
        AgentRestart = "agent_restart",
        DiagnosticBundle = "diagnostic_bundle",
    }
);

pub const MIN_FETCH_LOGS_LINES: u16 = 1;
pub const MAX_FETCH_LOGS_LINES: u16 = 500;
pub const DEFAULT_FETCH_LOGS_LINES: u16 = 200;
pub const MAX_LOG_EXCERPT_LINES: u16 = MAX_FETCH_LOGS_LINES;
pub const COMMANDS_SSE_PING_INTERVAL_S: f64 = 15.0;
pub const MAX_LOG_LINE_LENGTH: usize = 4000;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Command {
    pub id: String,
    pub command: CommandType,
    pub expires_at: DateTime,
    #[serde(default, deserialize_with = "lax")]
    pub lines: Option<u16>,
    #[serde(deserialize_with = "lax")]
    pub protocol_version: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct CommandResult {
    pub id: String,
    #[serde(deserialize_with = "lax")]
    pub successful: bool,
    #[serde(deserialize_with = "lax")]
    pub duration_s: f64,
    pub error_text: Option<String>,
}

#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct LogExcerpt {
    pub command_id: String,
    pub lines: Vec<String>,
    #[serde(deserialize_with = "lax")]
    pub dropped_lines: u64,
    pub source: String,
    pub captured_at: DateTime,
}

redacted_debug!(LogExcerpt {
    command_id,
    dropped_lines,
    source,
    captured_at
});

model!(Command, CommandResult, LogExcerpt);

impl Validate for Command {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        if let Some(lines) = self.lines {
            range("lines", lines, MIN_FETCH_LOGS_LINES, MAX_FETCH_LOGS_LINES)?;
        }
        range("protocol_version", self.protocol_version, 1, u64::MAX)
    }
}

impl Validate for CommandResult {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        ensure(self.duration_s >= 0.0, "duration_s: out of range")
    }
}

impl Validate for LogExcerpt {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("command_id", &self.command_id)?;
        ensure(
            self.lines.len() <= usize::from(MAX_LOG_EXCERPT_LINES),
            "lines: too many",
        )?;
        for line in &self.lines {
            length("lines", line, 0, MAX_LOG_LINE_LENGTH)?;
        }
        non_empty("source", &self.source)
    }
}

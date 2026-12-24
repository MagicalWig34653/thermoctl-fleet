//! The command channel (`agent/commands_channel.py`): server-sent events from
//! `GET /v1/commands`, a `wait=0` poll while the stream is down, and result
//! reports with an outbox. Nothing here executes anything.

use std::fmt;
use std::ops::ControlFlow;
use std::path::Path;
use std::time::Duration;

use fleet_protocol::commands::COMMANDS_SSE_PING_INTERVAL_S;
use fleet_protocol::maintenance::MaintenanceRequest;
use fleet_protocol::{Command, CommandResult, DesiredStateEvent, PROTOCOL_VERSION};
use serde_json::Value;

use crate::http::{Client, HttpError, Request, Response};
use crate::pytext;
use crate::registration::parse_and_clamp_retry_after;
use crate::safe_io::{read_text_safe, write_bytes_safe};

pub const DEFAULT_FALLBACK_POLL_INTERVAL_S: f64 = 60.0;
pub const MAX_OUTBOX_RESULTS: usize = 200;
const MAX_LAST_EVENT_ID_LENGTH: usize = 64;
/// The stream is idle between commands: three missed pings of headroom.
const READ_TIMEOUT: Duration = Duration::from_secs(3 * COMMANDS_SSE_PING_INTERVAL_S as u64);
/// More than any event fleet sends; bounds what one stream can make us hold.
const MAX_EVENT_BYTES: usize = 4 * 1024 * 1024;

#[derive(Debug)]
pub enum Item {
    Command(Command),
    /// Never executed, but reported if it has a legible id.
    Rejected {
        id: Option<String>,
        reason: String,
    },
    DesiredState(Box<DesiredStateEvent>),
    Maintenance(Box<MaintenanceRequest>),
}

#[derive(Debug)]
pub enum ChannelError {
    /// 401/403: the token will not start working again.
    Auth(String),
    /// The token was rotated away; the signed challenge gets a new one.
    ReauthRequired(String),
    /// A local state file cannot be used.
    State(String),
}

impl fmt::Display for ChannelError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Self::Auth(text) | Self::ReauthRequired(text) | Self::State(text)) = self;
        formatter.write_str(text)
    }
}

impl std::error::Error for ChannelError {}

fn state(error: impl fmt::Display) -> ChannelError {
    ChannelError::State(error.to_string())
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SseEvent {
    /// Empty for an ordinary message.
    pub event: String,
    pub data: String,
    pub id: String,
}

/// The line and field rules of `httpx_sse`.
#[derive(Debug, Default)]
pub struct SseDecoder {
    line: Vec<u8>,
    after_cr: bool,
    event: String,
    data: Vec<String>,
    data_bytes: usize,
    id: String,
    retry: bool,
}

/// An event larger than anything fleet sends.
#[derive(Debug, PartialEq, Eq)]
pub struct TooLarge;

impl SseDecoder {
    pub fn feed(&mut self, chunk: &[u8]) -> Result<Vec<SseEvent>, TooLarge> {
        let mut events = Vec::new();
        for &byte in chunk {
            let after_cr = std::mem::replace(&mut self.after_cr, byte == b'\r');
            match byte {
                b'\n' if after_cr => {}
                b'\r' | b'\n' => events.extend(self.end_line()),
                _ => self.line.push(byte),
            }
            if self.line.len() + self.data_bytes > MAX_EVENT_BYTES {
                return Err(TooLarge);
            }
        }
        Ok(events)
    }

    /// The last line may come without a line end; an event without its blank
    /// line is dropped.
    pub fn finish(&mut self) -> Option<SseEvent> {
        if self.line.is_empty() {
            return None;
        }
        self.end_line()
    }

    fn end_line(&mut self) -> Option<SseEvent> {
        let line = std::mem::take(&mut self.line);
        let line = String::from_utf8_lossy(&line);
        if line.is_empty() {
            if self.event.is_empty() && self.data.is_empty() && self.id.is_empty() && !self.retry {
                return None;
            }
            self.retry = false;
            self.data_bytes = 0;
            return Some(SseEvent {
                event: std::mem::take(&mut self.event),
                data: std::mem::take(&mut self.data).join("\n"),
                id: self.id.clone(),
            });
        }
        if line.starts_with(':') {
            return None;
        }
        let (field, value) = line.split_once(':').unwrap_or((&line, ""));
        let value = value.strip_prefix(' ').unwrap_or(value);
        match field {
            "event" => value.clone_into(&mut self.event),
            "data" => {
                self.data_bytes += value.len() + 1;
                self.data.push(value.to_owned());
            }
            "id" if !value.contains('\0') => value.clone_into(&mut self.id),
            "retry" => self.retry |= pytext::integer(value).is_some(),
            _ => {}
        }
        None
    }
}

fn best_effort_id(raw: &Value) -> Option<String> {
    raw.get("id")?.as_str().map(str::to_owned)
}

fn classify(parsed: Result<Command, serde_json::Error>, raw: Option<&Value>) -> Item {
    match parsed {
        Err(error) => Item::Rejected {
            id: raw.and_then(best_effort_id),
            reason: format!("malformed command or unknown command type: {error}"),
        },
        Ok(command) if command.protocol_version > PROTOCOL_VERSION => Item::Rejected {
            id: Some(command.id),
            reason: format!(
                "command protocol_version {} is newer than this agent understands \
                 (PROTOCOL_VERSION={PROTOCOL_VERSION}) -- section 18.2: rejected, not executed.",
                command.protocol_version
            ),
        },
        Ok(command) => Item::Command(command),
    }
}

/// The `data:` of an ordinary event.
pub fn parse_command_event(data: &str) -> Item {
    let parsed = serde_json::from_str::<Command>(data);
    let raw = parsed
        .is_err()
        .then(|| serde_json::from_str::<Value>(data).ok())
        .flatten();
    classify(parsed, raw.as_ref())
}

fn parse_named_event(name: &str, data: &str) -> Option<Item> {
    let parsed = if name == "desired_state" {
        serde_json::from_str(data).map(|event| Item::DesiredState(Box::new(event)))
    } else {
        serde_json::from_str(data).map(|request| Item::Maintenance(Box::new(request)))
    };
    parsed
        .inspect_err(|error| warning!("Malformed {name} event, ignoring it ({error})."))
        .ok()
}

fn bounded_event_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= MAX_LAST_EVENT_ID_LENGTH
        && value
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f' | b'.'))
}

/// The bookmark goes into a request header, so only a plain one is used. An
/// unusable file means "everything is still pending".
fn read_last_event_id(path: &Path) -> Option<String> {
    let raw = read_text_safe(path).ok()??;
    let raw = pytext::strip(&raw);
    if raw.is_empty() {
        return None;
    }
    if !bounded_event_id(raw) {
        warning!(
            "Persisted Last-Event-ID failed the charset/length check; ignoring it and resuming \
             from 0."
        );
        return None;
    }
    Some(raw.to_owned())
}

fn write_last_event_id(path: &Path, id: &str) -> Result<(), ChannelError> {
    if id.is_empty() {
        return Ok(());
    }
    write_bytes_safe(path, id.as_bytes(), 0o600).map_err(state)
}

fn commands_request(target: &str, last_event_id_path: &Path) -> Request {
    let request = Request::get(target);
    match read_last_event_id(last_event_id_path) {
        Some(id) => request.header("Last-Event-ID", &id),
        None => request,
    }
}

pub struct ChannelOptions<'a> {
    pub fallback_poll_interval_s: f64,
    pub sleep: &'a dyn Fn(f64),
}

type OnContact<'a> = dyn FnMut(bool) -> Result<(), ChannelError> + 'a;
type Handler<'a> = dyn FnMut(Item) -> Result<ControlFlow<()>, ChannelError> + 'a;

enum Attempt {
    Unavailable(String),
    Stop,
    Failed(ChannelError),
}

impl From<ChannelError> for Attempt {
    fn from(error: ChannelError) -> Self {
        Self::Failed(error)
    }
}

impl From<HttpError> for Attempt {
    fn from(error: HttpError) -> Self {
        Self::Unavailable(error.to_string())
    }
}

fn check_status(status: u16, challenge: Option<&str>, description: &str) -> Result<(), Attempt> {
    let refused = format!("{description} was refused: {status}");
    if status == 401 && challenge.is_some_and(|c| c.contains("error=\"reauth_required\"")) {
        return Err(ChannelError::ReauthRequired(refused).into());
    }
    match status {
        200 => Ok(()),
        401 | 403 => Err(ChannelError::Auth(refused).into()),
        _ => Err(Attempt::Unavailable(refused)),
    }
}

fn deliver(item: Item, handle: &mut Handler) -> Result<(), Attempt> {
    match handle(item)? {
        ControlFlow::Continue(()) => Ok(()),
        ControlFlow::Break(()) => Err(Attempt::Stop),
    }
}

fn on_event(event: SseEvent, path: &Path, handle: &mut Handler) -> Result<(), Attempt> {
    if !event.data.is_empty() {
        let item = match event.event.as_str() {
            name @ ("desired_state" | "maintenance") => parse_named_event(name, &event.data),
            _ => Some(parse_command_event(&event.data)),
        };
        if let Some(item) = item {
            deliver(item, handle)?;
        }
    }
    // Only now, with the item handled: fleet resumes strictly after this id.
    write_last_event_id(path, &event.id)?;
    Ok(())
}

fn stream_once(
    client: &Client,
    path: &Path,
    on_contact: &mut OnContact,
    handle: &mut Handler,
) -> Result<(), Attempt> {
    let request = commands_request("/v1/commands", path)
        .header("Accept", "text/event-stream")
        .header("Cache-Control", "no-store")
        .timeout(READ_TIMEOUT);
    let mut stream = client.open_stream(request, READ_TIMEOUT)?;
    let header = |name: &str| stream.headers.get(name).and_then(|v| v.to_str().ok());
    check_status(
        stream.status,
        header("WWW-Authenticate"),
        "GET /v1/commands (SSE)",
    )?;
    let event_stream = header("Content-Type")
        .and_then(|value| value.split(';').next())
        .is_some_and(|kind| kind.contains("text/event-stream"));
    on_contact(true)?;
    if !event_stream {
        return Err(Attempt::Unavailable("no event stream".into()));
    }
    let mut decoder = SseDecoder::default();
    while let Some(chunk) = stream.next_chunk()? {
        let events = decoder
            .feed(&chunk)
            .map_err(|TooLarge| Attempt::Unavailable("event too large".into()))?;
        for event in events {
            on_event(event, path, handle)?;
        }
    }
    if let Some(event) = decoder.finish() {
        on_event(event, path, handle)?;
    }
    Ok(())
}

/// The poll counterpart of the maintenance event. Best effort: a failure here
/// never costs the commands of the same poll.
fn poll_maintenance(client: &Client) -> Vec<Item> {
    let response = match client.send(Request::get("/v1/maintenance/requests")) {
        Ok(response) => response,
        Err(error) => {
            warning!("Maintenance poll failed ({error}).");
            return Vec::new();
        }
    };
    if response.status != 200 {
        warning!("Maintenance poll answered {}.", response.status);
        return Vec::new();
    }
    let Ok(body) = serde_json::from_slice::<Value>(&response.body) else {
        warning!("Maintenance poll returned no JSON, ignoring it.");
        return Vec::new();
    };
    body.as_array()
        .into_iter()
        .flatten()
        .filter_map(|raw| parse_named_event("maintenance", &raw.to_string()))
        .collect()
}

/// The commands, and the interval fleet asks for. No bookmark is written:
/// these entries carry no event id.
fn poll_once(client: &Client, path: &Path) -> Result<(Vec<Item>, Option<String>), Attempt> {
    let response: Response = client.send(commands_request("/v1/commands?wait=0", path))?;
    check_status(
        response.status,
        response.header("WWW-Authenticate"),
        "GET /v1/commands?wait=0",
    )?;
    let raw: Vec<Value> = serde_json::from_slice(&response.body)
        .map_err(|_| Attempt::Unavailable("the poll answer is no list".into()))?;
    let mut items: Vec<Item> = raw
        .iter()
        .map(|raw| classify(serde_json::from_value(raw.clone()), Some(raw)))
        .collect();
    items.extend(poll_maintenance(client));
    let retry_after = response.header("Retry-After").map(str::to_owned);
    Ok((items, retry_after))
}

fn poll_and_deliver(
    client: &Client,
    path: &Path,
    options: &ChannelOptions,
    on_contact: &mut OnContact,
    handle: &mut Handler,
) -> Result<f64, Attempt> {
    let (items, retry_after) = poll_once(client, path)?;
    on_contact(true)?;
    for item in items {
        deliver(item, handle)?;
    }
    Ok(parse_and_clamp_retry_after(
        retry_after.as_deref(),
        options.fallback_poll_interval_s,
    ))
}

/// Stream, and while that fails one poll per interval, until the handler
/// breaks (`Ok`) or something retrying cannot mend.
pub fn receive_commands(
    client: &Client,
    last_event_id_path: &Path,
    options: &ChannelOptions,
    on_contact: &mut OnContact,
    handle: &mut Handler,
) -> Result<(), ChannelError> {
    loop {
        match stream_once(client, last_event_id_path, on_contact, handle) {
            Ok(()) => {}
            Err(Attempt::Stop) => return Ok(()),
            Err(Attempt::Failed(error)) => return Err(error),
            Err(Attempt::Unavailable(error)) => {
                on_contact(false)?;
                warning!("SSE command stream unavailable ({error}); falling back to polling.");
            }
        }
        let wait = match poll_and_deliver(client, last_event_id_path, options, on_contact, handle) {
            Ok(wait) => wait,
            Err(Attempt::Stop) => return Ok(()),
            Err(Attempt::Failed(error)) => return Err(error),
            Err(Attempt::Unavailable(error)) => {
                on_contact(false)?;
                warning!("Command poll fallback failed too ({error}); retrying later.");
                options.fallback_poll_interval_s
            }
        };
        (options.sleep)(wait);
    }
}

#[derive(Debug)]
pub enum ReportError {
    /// Fleet said no; sending the same again will not change that.
    Refused(String),
    State(String),
}

impl fmt::Display for ReportError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Self::Refused(text) | Self::State(text)) = self;
        formatter.write_str(text)
    }
}

impl std::error::Error for ReportError {}

fn report_state(error: impl fmt::Display) -> ReportError {
    ReportError::State(error.to_string())
}

/// An unsafe path counts as "nothing buffered"; unreadable content is an error.
fn load_outbox(path: &Path) -> Result<Vec<CommandResult>, ReportError> {
    let Ok(Some(raw)) = read_text_safe(path) else {
        return Ok(Vec::new());
    };
    let raw = pytext::strip(&raw);
    if raw.is_empty() {
        return Ok(Vec::new());
    }
    serde_json::from_str(raw)
        .map_err(|_| ReportError::State(format!("{}: not a result list", path.display())))
}

fn save_outbox(path: &Path, results: &[CommandResult]) -> Result<(), ReportError> {
    let text = serde_json::to_string(results).map_err(report_state)?;
    write_bytes_safe(path, text.as_bytes(), 0o600).map_err(report_state)
}

/// The outer error is local; the inner one means fleet was not reached.
fn post_result(
    client: &Client,
    result: &CommandResult,
) -> Result<Result<Response, HttpError>, ReportError> {
    let body = serde_json::to_string(result).map_err(report_state)?;
    // The id was checked before anything was executed or reported.
    let target = format!("/v1/commands/{}/result", result.id);
    Ok(client.send(Request::post(&target).json(body)))
}

/// Retries what is buffered, also without a new result to send.
pub fn flush_outbox(client: &Client, path: &Path) -> Result<(), ReportError> {
    let outbox = load_outbox(path)?;
    if outbox.is_empty() {
        return Ok(());
    }
    let mut remaining: &[CommandResult] = &[];
    for (index, result) in outbox.iter().enumerate() {
        match post_result(client, result)? {
            Ok(response) if response.status == 204 => {
                info!("Flushed buffered result for command '{}'.", result.id);
            }
            Ok(response) => warning!(
                "Buffered result for command '{}' was refused on retry ({}); dropping it.",
                result.id,
                response.status
            ),
            Err(error) => {
                warning!(
                    "Flushing {} buffered command result(s) failed ({error}); keeping the rest.",
                    outbox.len() - index
                );
                remaining = &outbox[index..];
                break;
            }
        }
    }
    save_outbox(path, remaining)
}

/// Reports a result, buffering it if fleet cannot be reached.
pub fn report_result(
    client: &Client,
    result: &CommandResult,
    outbox_path: &Path,
) -> Result<(), ReportError> {
    flush_outbox(client, outbox_path)?;
    match post_result(client, result)? {
        Ok(response) if response.status == 204 => Ok(()),
        Ok(response) => Err(ReportError::Refused(format!(
            "POST .../result was refused: {} {}",
            response.status,
            response.text()
        ))),
        Err(error) => {
            warning!("Reporting command result failed ({error}); buffering.");
            let mut outbox = load_outbox(outbox_path)?;
            outbox.push(result.clone());
            let excess = outbox.len().saturating_sub(MAX_OUTBOX_RESULTS);
            save_outbox(outbox_path, &outbox[excess..])
        }
    }
}

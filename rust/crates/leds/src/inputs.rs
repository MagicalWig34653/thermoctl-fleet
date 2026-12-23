//! The four local input files. The line format is the watchdog's, duplicated here as in Go.

use std::collections::HashMap;
use std::fs::File;
use std::io::{BufRead, BufReader, ErrorKind, Read};
use std::num::IntErrorKind;
use std::path::Path;

/// Go's bufio.Scanner refuses lines of this length.
const MAX_LINE: usize = 64 * 1024;

type Values = HashMap<Vec<u8>, Vec<u8>>;

pub struct WatchdogState {
    pub desired: Vec<u8>,
    pub since: i64,
}

pub struct HealthReport {
    pub timestamp: i64,
    pub digest: Vec<u8>,
}

/// Written on state transitions only, so it has no timestamp.
pub struct RegistrationStatus {
    pub status: Vec<u8>,
}

pub struct AgentStatus {
    pub timestamp: i64,
    /// `ok` / `lost`
    pub cloud_contact: Vec<u8>,
    /// `none` / `open`
    pub fault: Vec<u8>,
    /// `ok` / `stalled`
    pub control: Vec<u8>,
}

/// The text Go prints for an operating system error.
pub fn go_error(e: &std::io::Error) -> String {
    let text = e.to_string();
    let text = text.split(" (os error").next().unwrap_or_default();
    let mut chars = text.chars();
    let first = chars.next().map(|c| c.to_ascii_lowercase());
    first.into_iter().chain(chars).collect()
}

/// Like Go's %q for printable ASCII; for log messages only.
fn quote(bytes: &[u8]) -> String {
    format!("{:?}", String::from_utf8_lossy(bytes))
}

/// Go's strings.TrimSpace: stops at the first byte that is not valid UTF-8.
fn trim(b: &[u8]) -> &[u8] {
    let head = b.utf8_chunks().next().map_or("", |c| c.valid());
    let b = &b[head.len() - head.trim_start().len()..];
    let tail = b.utf8_chunks().last().filter(|c| c.invalid().is_empty());
    let tail = tail.map_or("", |c| c.valid());
    &b[..b.len() - (tail.len() - tail.trim_end().len())]
}

fn read_values(mut r: impl BufRead, file: &str) -> Result<Values, String> {
    let mut values = Values::new();
    loop {
        let mut line = Vec::new();
        let mut limited = r.by_ref().take(MAX_LINE as u64);
        let read = limited.read_until(b'\n', &mut line);
        if read.map_err(|e| go_error(&e))? == 0 {
            return Ok(values);
        }
        if line.len() == MAX_LINE && line.last() != Some(&b'\n') {
            return Err("bufio.Scanner: token too long".into());
        }
        let line = trim(&line);
        if line.is_empty() || line.starts_with(b"#") {
            continue;
        }
        let Some(eq) = line.iter().position(|&c| c == b'=') else {
            return Err(format!("{file}: line without '=': {}", quote(line)));
        };
        values.insert(trim(&line[..eq]).to_vec(), trim(&line[eq + 1..]).to_vec());
    }
}

fn take(values: &mut Values, key: &str) -> Vec<u8> {
    values.remove(key.as_bytes()).unwrap_or_default()
}

/// A required field with Unix seconds.
fn timestamp(values: &mut Values, key: &str, file: &str) -> Result<i64, String> {
    let value = take(values, key);
    if value.is_empty() {
        return Err(format!("{file}: \"{key}\" is missing or empty"));
    }
    let text = std::str::from_utf8(&value).unwrap_or("x");
    text.parse::<i64>().map_err(|e| {
        let why = match e.kind() {
            IntErrorKind::PosOverflow | IntErrorKind::NegOverflow => "value out of range",
            _ => "invalid syntax",
        };
        let value = quote(&value);
        format!(
            "{file}: \"{key}\" is not a Unix timestamp: strconv.ParseInt: parsing {value}: {why}"
        )
    })
}

/// None for an empty path or a file that does not exist yet.
fn load(path: &Path, file: &str) -> Result<Option<Values>, String> {
    if path.as_os_str().is_empty() {
        return Ok(None);
    }
    let name = path.display();
    let handle = match File::open(path) {
        Ok(handle) => handle,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("open {name}: {}", go_error(&e))),
    };
    if handle.metadata().is_ok_and(|m| m.is_dir()) {
        return Err(format!("read {name}: is a directory"));
    }
    read_values(BufReader::new(handle), file).map(Some)
}

pub fn load_state(path: &Path) -> Result<Option<WatchdogState>, String> {
    let file = "state file";
    let Some(mut v) = load(path, file)? else {
        return Ok(None);
    };
    Ok(Some(WatchdogState {
        since: timestamp(&mut v, "since", file)?,
        desired: take(&mut v, "desired"),
    }))
}

pub fn load_health(path: &Path) -> Result<Option<HealthReport>, String> {
    let file = "health report";
    let Some(mut v) = load(path, file)? else {
        return Ok(None);
    };
    Ok(Some(HealthReport {
        timestamp: timestamp(&mut v, "timestamp", file)?,
        digest: take(&mut v, "digest"),
    }))
}

pub fn load_registration(path: &Path) -> Result<Option<RegistrationStatus>, String> {
    let values = load(path, "registration status file")?;
    Ok(values.map(|mut v| RegistrationStatus {
        status: take(&mut v, "status"),
    }))
}

pub fn load_agent_status(path: &Path) -> Result<Option<AgentStatus>, String> {
    let file = "agent status file";
    let Some(mut v) = load(path, file)? else {
        return Ok(None);
    };
    Ok(Some(AgentStatus {
        timestamp: timestamp(&mut v, "timestamp", file)?,
        cloud_contact: take(&mut v, "cloud_contact"),
        fault: take(&mut v, "fault"),
        control: take(&mut v, "control"),
    }))
}

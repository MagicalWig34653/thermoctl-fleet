//! The state file and the health report: "key=value" lines, "#" starts a comment.
//! Values stay raw bytes, as in Go.

use crate::{go_error, quote};
use std::collections::HashMap;
use std::fs::File;
use std::io::{BufRead, BufReader, Read};
use std::num::IntErrorKind;
use std::path::Path;

/// Go's bufio.Scanner refuses lines of this length.
const MAX_LINE: usize = 64 * 1024;

#[derive(Debug, Default, PartialEq)]
pub struct State {
    pub desired: Vec<u8>,
    pub proven: Vec<u8>,
    pub since: i64,
    pub esim_previous_profile: Vec<u8>,
    pub esim_deadline: i64,
}

#[derive(Debug, PartialEq)]
pub struct Health {
    pub timestamp: i64,
    pub digest: Vec<u8>,
    pub version: Vec<u8>,
}

/// Go's strings.TrimSpace: stops at the first byte that is not valid UTF-8.
fn trim(b: &[u8]) -> &[u8] {
    let head = b.utf8_chunks().next().map_or("", |c| c.valid());
    let b = &b[head.len() - head.trim_start().len()..];
    let tail = b.utf8_chunks().last().filter(|c| c.invalid().is_empty());
    let tail = tail.map_or("", |c| c.valid());
    &b[..b.len() - (tail.len() - tail.trim_end().len())]
}

struct Values(HashMap<Vec<u8>, Vec<u8>>, &'static str);

impl Values {
    fn read(mut r: impl BufRead, file: &'static str) -> Result<Self, String> {
        let mut values = HashMap::new();
        loop {
            let mut line = Vec::new();
            let mut limited = r.by_ref().take(MAX_LINE as u64);
            let read = limited.read_until(b'\n', &mut line);
            if read.map_err(|e| go_error(&e))? == 0 {
                return Ok(Values(values, file));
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

    fn take(&mut self, key: &str) -> Vec<u8> {
        self.0.remove(key.as_bytes()).unwrap_or_default()
    }

    fn required(&mut self, key: &str) -> Result<Vec<u8>, String> {
        let value = self.take(key);
        if value.is_empty() {
            return Err(format!("{}: '{key}' is missing or empty", self.1));
        }
        Ok(value)
    }

    /// Unix seconds, empty -> 0.
    fn timestamp(&self, key: &str, value: &[u8]) -> Result<i64, String> {
        if value.is_empty() {
            return Ok(0);
        }
        let text = std::str::from_utf8(value).unwrap_or("x");
        text.parse::<i64>().map_err(|e| {
            let why = match e.kind() {
                IntErrorKind::PosOverflow | IntErrorKind::NegOverflow => "value out of range",
                _ => "invalid syntax",
            };
            let (file, value) = (self.1, quote(value));
            format!(
                "{file}: \"{key}\" is not a Unix timestamp: strconv.ParseInt: parsing {value}: {why}"
            )
        })
    }
}

pub fn parse_state(r: impl BufRead) -> Result<State, String> {
    let mut v = Values::read(r, "state file")?;
    let desired = v.required("desired")?;
    let since = v.take("since");
    let since = v.timestamp("since", &since)?;
    let esim_deadline = v.take("esim_deadline");
    let esim_deadline = v.timestamp("esim_deadline", &esim_deadline)?;
    Ok(State {
        desired,
        proven: v.take("proven"),
        since,
        esim_previous_profile: v.take("esim_previous_profile"),
        esim_deadline,
    })
}

pub fn parse_health(r: impl BufRead) -> Result<Health, String> {
    let mut v = Values::read(r, "health report")?;
    let timestamp = v.required("timestamp")?;
    Ok(Health {
        timestamp: v.timestamp("timestamp", &timestamp)?,
        digest: v.take("digest"),
        version: v.take("version"),
    })
}

fn open_and_parse<T>(
    path: &Path,
    parse: fn(BufReader<File>) -> Result<T, String>,
) -> Result<T, String> {
    let name = path.display();
    let file = File::open(path).map_err(|e| format!("open {name}: {}", go_error(&e)))?;
    if file.metadata().is_ok_and(|m| m.is_dir()) {
        return Err(format!("read {name}: is a directory"));
    }
    parse(BufReader::new(file))
}

pub fn load_state(path: &Path) -> Result<State, String> {
    open_and_parse(path, parse_state)
}

pub fn read_health(path: &Path) -> Result<Health, String> {
    open_and_parse(path, parse_health)
}

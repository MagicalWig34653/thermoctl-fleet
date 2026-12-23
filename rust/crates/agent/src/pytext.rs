//! The few places where Python's reading of text differs from Rust's and the
//! difference would show on disk or in what leaves the device.

use std::io::{self, Write};

use std::sync::LazyLock;

use jiff::Timestamp;
use jiff::tz::Offset;
use regex::Regex;

/// `str.isspace()`.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `str.strip()`.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// `str.rstrip()`.
pub fn rstrip(text: &str) -> &str {
    text.trim_end_matches(is_space)
}

/// `str.splitlines()`.
pub fn splitlines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((at, c)) = chars.next() {
        if !matches!(
            c,
            '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'
                ..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
        ) {
            continue;
        }
        lines.push(&text[start..at]);
        start = at + c.len_utf8();
        if c == '\r' && chars.next_if(|&(_, next)| next == '\n').is_some() {
            start += 1;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// Python reads every Unicode decimal digit; each script has them as a run
/// of ten in order.
fn ascii_digits(text: &str) -> String {
    static DIGIT: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"^\d$").ok());
    let is_digit = |c: char| {
        DIGIT
            .as_ref()
            .is_some_and(|digit| digit.is_match(c.encode_utf8(&mut [0; 4])))
    };
    text.chars()
        .map(|c| {
            if c.is_ascii() || !is_digit(c) {
                return c;
            }
            let before = (1..50)
                .take_while(|&back| char::from_u32(u32::from(c) - back).is_some_and(is_digit))
                .count();
            char::from(b'0' + (before % 10) as u8)
        })
        .collect()
}

/// `float(text)`.
pub fn float(text: &str) -> Option<f64> {
    let normalized = ascii_digits(strip(text));
    let text = normalized.as_str();
    if text.contains('_') {
        let bytes = text.as_bytes();
        let digit = |at: usize| bytes.get(at).is_some_and(u8::is_ascii_digit);
        let well_placed = (0..bytes.len())
            .filter(|&at| bytes[at] == b'_')
            .all(|at| at > 0 && digit(at - 1) && digit(at + 1));
        return well_placed.then(|| text.replace('_', "").parse().ok())?;
    }
    text.parse().ok()
}

/// `int(text)`.
pub fn integer(text: &str) -> Option<i64> {
    let text = strip(text);
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let bytes = digits.as_bytes();
    let digit = |at: usize| bytes.get(at).is_some_and(u8::is_ascii_digit);
    let plain = !bytes.is_empty()
        && (0..bytes.len())
            .all(|at| digit(at) || (bytes[at] == b'_' && at > 0 && digit(at - 1) && digit(at + 1)));
    plain.then(|| text.replace('_', "").parse().ok())?
}

/// `datetime.isoformat()` of a UTC time: microseconds only if there are any.
pub fn isoformat(at: Timestamp) -> String {
    let time = Offset::UTC.to_datetime(at);
    let micros = time.subsec_nanosecond() / 1000;
    let fraction = if micros == 0 {
        String::new()
    } else {
        format!(".{micros:06}")
    };
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{fraction}+00:00",
        time.year(),
        time.month(),
        time.day(),
        time.hour(),
        time.minute(),
        time.second()
    )
}

/// `repr(text)` as far as a log line needs it: quoted, on one line.
pub fn repr(text: &str) -> String {
    let mut out = String::from("'");
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c.is_control() => out.push_str(&format!("\\x{:02x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push('\'');
    out
}

struct Spaced;

impl serde_json::ser::Formatter for Spaced {
    fn begin_array_value<W: ?Sized + Write>(&mut self, out: &mut W, first: bool) -> io::Result<()> {
        if first { Ok(()) } else { out.write_all(b", ") }
    }

    fn begin_object_key<W: ?Sized + Write>(&mut self, out: &mut W, first: bool) -> io::Result<()> {
        if first { Ok(()) } else { out.write_all(b", ") }
    }

    fn begin_object_value<W: ?Sized + Write>(&mut self, out: &mut W) -> io::Result<()> {
        out.write_all(b": ")
    }
}

/// `json.dumps(value, ensure_ascii=False)` with its default separators; the
/// order of keys is the order in which `value` serializes them.
pub fn json_dumps<T: serde::Serialize + ?Sized>(value: &T) -> serde_json::Result<String> {
    let mut out = Vec::new();
    value.serialize(&mut serde_json::Serializer::with_formatter(
        &mut out, Spaced,
    ))?;
    Ok(String::from_utf8_lossy(&out).into_owned())
}

/// `json.dumps(value)` with its default `ensure_ascii`.
pub fn json_dumps_ascii<T: serde::Serialize + ?Sized>(value: &T) -> serde_json::Result<String> {
    let text = json_dumps(value)?;
    let mut out = String::with_capacity(text.len());
    // Anything outside printable ASCII can only stand inside a string.
    for c in text.chars() {
        if c < '\u{7f}' {
            out.push(c);
        } else {
            for unit in c.encode_utf16(&mut [0; 2]) {
                out.push_str(&format!("\\u{unit:04x}"));
            }
        }
    }
    Ok(out)
}

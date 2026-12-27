//! The allowlist deciding what `fetch_logs` may upload (port of
//! `agent/log_filter.py`, whose module text holds the reasoning). Filtering
//! happens here, on the device, never in the cloud. A line that no table entry
//! names is dropped or reduced, never passed through.

use std::sync::LazyLock;

use regex::Regex;

use crate::pytext;

include!("log_filter_tables.rs");

const UNAPPROVED: &str = "<nicht freigegebene Meldung>";
const MASK: &str = "<wert>";

/// The expressions are constants of this module; the corpus test runs them all.
fn regex(pattern: &str) -> Regex {
    Regex::new(pattern).expect("a constant expression")
}

static LINE: LazyLock<Regex> = LazyLock::new(|| {
    regex(
        r"^(?<date>\d{4}-\d{2}-\d{2}) (?<time>[0-9:,]+) (?<level>DEBUG|INFO|WARNING|ERROR|CRITICAL)[\s\x1c-\x1f]+(?<logger>[\p{L}\p{N}_.]+): (?<rest>.*)$",
    )
});
static EXTRA_KEY: LazyLock<Regex> = LazyLock::new(|| regex(r"([A-Za-z_][A-Za-z0-9_]*)="));
static ZONE_COMMAND_TOPIC: LazyLock<Regex> = LazyLock::new(|| {
    regex(
        r"^(?<prefix>[^/]+)/zones/(?<zone>\d+)/command/(?<kind>[a-z_]+)(?:/(?<key>[A-Za-z0-9_]+))?$",
    )
});
static LEGACY_TOPIC: LazyLock<Regex> =
    LazyLock::new(|| regex(r"^heizung/thermostate/\d+/(?<attribute>[A-Za-z_]+)/get$"));
static SHAPES: LazyLock<Vec<(&str, Regex)>> = LazyLock::new(|| {
    SAFE_KEY_SHAPES
        .iter()
        .map(|(key, pattern)| (*key, regex(pattern)))
        .collect()
});
type Template = (Regex, &'static [(&'static str, &'static str)]);
static TEMPLATES: LazyLock<Vec<Template>> = LazyLock::new(|| {
    WARN_TEMPLATES
        .iter()
        .map(|(pattern, placeholders)| (regex(&format!("^(?:{pattern})$")), *placeholders))
        .collect()
});

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FilteredLog {
    pub lines: Vec<String>,
    /// Lines that did not survive with their real content.
    pub dropped: u64,
}

/// The leading segment of a command topic is never kept: any publisher on a
/// shared broker chooses it.
fn mask_zone_command_topic(value: &str) -> Option<String> {
    let found = ZONE_COMMAND_TOPIC.captures(value)?;
    let kind = &found["kind"];
    let zone = &found["zone"];
    let key = found.name("key").map(|key| key.as_str());
    let kept = format!("{MASK}/zones/{zone}/command/{kind}");
    Some(match key {
        _ if !COMMAND_KINDS.contains(&kind) => MASK.to_owned(),
        None if COMMAND_KINDS_WITHOUT_KEY.contains(&kind) => kept,
        _ if COMMAND_KINDS_WITHOUT_KEY.contains(&kind) => MASK.to_owned(),
        Some(key) if kind == "mode" && key.bytes().all(|b| b.is_ascii_digit()) => {
            format!("{kept}/{key}")
        }
        Some(key) if kind == "parameter" && KNOWN_PARAMETER_NAMES.contains(&key) => {
            format!("{kept}/{key}")
        }
        _ => MASK.to_owned(),
    })
}

fn mask_topic(value: &str) -> String {
    if let Some(masked) = mask_zone_command_topic(value) {
        return masked;
    }
    match LEGACY_TOPIC.captures(value) {
        Some(found) if LEGACY_ATTRIBUTES.contains(&&found["attribute"]) => value.to_owned(),
        _ => MASK.to_owned(),
    }
}

/// The ` | key=value` tail: unknown keys disappear altogether.
fn mask_extra_tail(tail: &str) -> String {
    let keys: Vec<_> = EXTRA_KEY.captures_iter(tail).collect();
    let mut kept = Vec::new();
    for (index, found) in keys.iter().enumerate() {
        let (Some(whole), Some(key)) = (found.get(0), found.get(1)) else {
            continue;
        };
        let end = keys
            .get(index + 1)
            .and_then(|next| next.get(0))
            .map_or(tail.len(), |next| next.start());
        let (key, value) = (key.as_str(), pytext::rstrip(&tail[whole.end()..end]));
        if key == "topic" {
            kept.push(format!("topic={}", mask_topic(value)));
        } else if let Some((_, shape)) = SHAPES.iter().find(|(name, _)| *name == key) {
            let value = if shape.is_match(value) { value } else { MASK };
            kept.push(format!("{key}={value}"));
        } else if ALWAYS_MASKED_KEYS.contains(&key) {
            kept.push(format!("{key}={MASK}"));
        }
    }
    kept.join(" ")
}

fn mask_warn_message(message: &str) -> Option<String> {
    if WARN_FIXED_MESSAGES.contains(&message) {
        return Some(message.to_owned());
    }
    for (pattern, placeholders) in TEMPLATES.iter() {
        let Some(found) = pattern.captures(message) else {
            continue;
        };
        let mut replacements: Vec<_> = placeholders
            .iter()
            .filter_map(|(name, placeholder)| Some((found.name(name)?.range(), *placeholder)))
            .collect();
        // Rightmost first, so that earlier offsets stay valid.
        replacements.sort_by_key(|(range, _)| std::cmp::Reverse(range.start));
        let mut masked = message.to_owned();
        for (range, placeholder) in replacements {
            masked.replace_range(range, placeholder);
        }
        return Some(masked);
    }
    None
}

fn filter_line(line: &str) -> (Option<String>, bool) {
    // Python's `$` also matches before one final newline.
    let line = line.strip_suffix('\n').unwrap_or(line);
    let Some(found) = LINE.captures(line) else {
        return (None, true);
    };
    let (Some(rest), Some(level)) = (found.name("rest"), found.name("level")) else {
        return (None, true);
    };
    let (message, tail) = match rest.as_str().split_once(" | ") {
        Some((message, tail)) => (message, Some(tail)),
        None => (rest.as_str(), None),
    };
    let prefix = &line[..rest.start()];
    let masked = match level.as_str() {
        "INFO" if INFO_FIXED_MESSAGES.contains(&message) => message.to_owned(),
        "WARNING" | "ERROR" | "CRITICAL" => match mask_warn_message(message) {
            Some(masked) => masked,
            None => return (Some(format!("{prefix}{UNAPPROVED}")), true),
        },
        _ => return (None, true),
    };
    let tail = tail.map(mask_extra_tail).unwrap_or_default();
    let separator = if tail.is_empty() { "" } else { " | " };
    (Some(format!("{prefix}{masked}{separator}{tail}")), false)
}

pub fn filter_log_lines(raw_lines: &[String]) -> FilteredLog {
    let mut lines = Vec::new();
    let mut dropped = 0;
    for raw in raw_lines {
        let (kept, was_dropped) = filter_line(raw);
        lines.extend(kept);
        dropped += u64::from(was_dropped);
    }
    FilteredLog { lines, dropped }
}

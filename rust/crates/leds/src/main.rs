//! thermoctl-leds: the status LEDs (section 23). Every input is a local file, every output a
//! sysfs write. `-check-mode` only reads and prints the agent status file.

mod decide;
mod inputs;
mod sysfs;
#[cfg(test)]
mod tests;

use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const POLL_INTERVAL: Duration = Duration::from_secs(5);
/// Three heartbeat intervals.
const DEFAULT_STALE_AFTER: i64 = 3 * 120 * 1_000_000_000;

pub struct Flags {
    pub state_file: PathBuf,
    pub health_file: PathBuf,
    pub registration_file: PathBuf,
    pub agent_status_file: PathBuf,
    pub led_device: PathBuf,
    pub led_system: PathBuf,
    /// Nanoseconds.
    pub stale_after: i64,
    pub check_mode: bool,
}

fn log(message: &str) {
    let _ = writeln!(std::io::stderr(), "{message}");
}

/// Go's time.ParseDuration, in nanoseconds.
fn parse_duration(text: &str) -> Option<i64> {
    const LIMIT: u128 = 1 << 63;
    let negative = text.starts_with('-');
    let mut rest = text.strip_prefix(['-', '+']).unwrap_or(text);
    if rest == "0" {
        return Some(0);
    }
    if rest.is_empty() {
        return None;
    }
    let digits = |s: &str| s.find(|c: char| !c.is_ascii_digit()).unwrap_or(s.len());
    let mut total: u128 = 0;
    while !rest.is_empty() {
        let (whole, tail) = rest.split_at(digits(rest));
        let (fraction, tail) = match tail.strip_prefix('.') {
            Some(tail) => tail.split_at(digits(tail)),
            None => ("", tail),
        };
        if whole.is_empty() && fraction.is_empty() {
            return None;
        }
        let unit_end = tail
            .find(|c: char| c.is_ascii_digit() || c == '.')
            .unwrap_or(tail.len());
        let (unit, tail) = tail.split_at(unit_end);
        let unit: u128 = match unit {
            "ns" => 1,
            "us" | "\u{b5}s" | "\u{3bc}s" => 1_000,
            "ms" => 1_000_000,
            "s" => 1_000_000_000,
            "m" => 60_000_000_000,
            "h" => 3_600_000_000_000,
            _ => return None,
        };
        let whole: u128 = if whole.is_empty() {
            0
        } else {
            whole.parse().ok().filter(|v| *v <= LIMIT)?
        };
        // Go ignores fraction digits beyond what fits.
        let (mut numerator, mut scale) = (0u128, 1f64);
        for digit in fraction.bytes() {
            let next = numerator * 10 + u128::from(digit - b'0');
            if next > LIMIT {
                break;
            }
            numerator = next;
            scale *= 10.0;
        }
        let part = (numerator as f64 * (unit as f64 / scale)) as u128;
        total = total.checked_add(whole.checked_mul(unit)?.checked_add(part)?)?;
        if total > LIMIT {
            return None;
        }
        rest = tail;
    }
    if negative {
        i64::try_from(-(total as i128)).ok()
    } else {
        i64::try_from(total).ok()
    }
}

/// The syntax of Go's flag package. `Err` is the exit code.
fn parse_flags(mut args: impl Iterator<Item = String>) -> Result<Flags, u8> {
    let mut flags = Flags {
        state_file: "/var/lib/thermoctl-watchdog/state.env".into(),
        health_file: "/run/thermoctl-agent/health.env".into(),
        registration_file: "/var/lib/thermoctl-agent/registration_status".into(),
        agent_status_file: "/run/thermoctl-agent/led-status.env".into(),
        led_device: "/sys/class/leds/thermoctl-device/brightness".into(),
        led_system: "/sys/class/leds/thermoctl-system/brightness".into(),
        stale_after: DEFAULT_STALE_AFTER,
        check_mode: false,
    };
    let fail = |message: String| {
        log(&message);
        2
    };
    while let Some(arg) = args.next() {
        let Some(name) = arg.strip_prefix('-').filter(|n| !n.is_empty()) else {
            break;
        };
        if name == "-" {
            break;
        }
        let name = name.strip_prefix('-').unwrap_or(name);
        if name.starts_with(['-', '=']) {
            return Err(fail(format!("bad flag syntax: {arg}")));
        }
        let (name, value) = match name.split_once('=') {
            Some((name, value)) => (name, Some(value.to_owned())),
            None => (name, None),
        };
        if name == "check-mode" {
            flags.check_mode = match value.as_deref() {
                None | Some("1" | "t" | "T" | "true" | "TRUE" | "True") => true,
                Some("0" | "f" | "F" | "false" | "FALSE" | "False") => false,
                _ => return Err(fail(format!("invalid boolean value for -{name}"))),
            };
            continue;
        }
        let slot = match name {
            "state-file" => Some(&mut flags.state_file),
            "health-file" => Some(&mut flags.health_file),
            "registration-status-file" => Some(&mut flags.registration_file),
            "agent-status-file" => Some(&mut flags.agent_status_file),
            "led-device" => Some(&mut flags.led_device),
            "led-system" => Some(&mut flags.led_system),
            "stale-after" => None,
            "h" | "help" => return Err(0),
            _ => return Err(fail(format!("flag provided but not defined: -{name}"))),
        };
        let value = value
            .or_else(|| args.next())
            .ok_or_else(|| fail(format!("flag needs an argument: -{name}")))?;
        match slot {
            Some(slot) => *slot = value.into(),
            None => {
                flags.stale_after = parse_duration(&value)
                    .ok_or_else(|| fail(format!("invalid value for flag -{name}: parse error")))?;
            }
        }
    }
    Ok(flags)
}

/// An unreadable or malformed input is reported and treated as absent.
fn or_report<T>(result: Result<Option<T>, String>, what: &str) -> Option<T> {
    result.unwrap_or_else(|e| {
        log(&format!("thermoctl-leds: reading {what}: {e}"));
        None
    })
}

fn apply_once(f: &Flags, now: impl FnOnce() -> i128) {
    let inputs = decide::Inputs {
        stale_after: f.stale_after,
        state: or_report(inputs::load_state(&f.state_file), "state file"),
        health: or_report(inputs::load_health(&f.health_file), "health report"),
        registration: or_report(
            inputs::load_registration(&f.registration_file),
            "registration status file",
        ),
        agent_status: or_report(
            inputs::load_agent_status(&f.agent_status_file),
            "agent status file",
        ),
        // Last: a file written while the others were read must not look like the future.
        now: now(),
    };
    if let Err(e) = sysfs::apply_pattern(&f.led_device, decide::decide_device(&inputs)) {
        log(&format!("thermoctl-leds: driving LED 1 (device): {e}"));
    }
    if let Err(e) = sysfs::apply_pattern(&f.led_system, decide::decide_system(&inputs)) {
        log(&format!("thermoctl-leds: driving LED 2 (system): {e}"));
    }
}

fn check_mode(agent_status_file: &Path, out: &mut impl Write) -> Result<(), String> {
    let status = inputs::load_agent_status(agent_status_file)?;
    let status = status.ok_or("agent status file is missing")?;
    let timestamp = status.timestamp.to_string();
    for (key, value) in [
        ("AGENT_STATUS_TIMESTAMP", timestamp.as_bytes()),
        ("CLOUD_CONTACT", &status.cloud_contact),
        ("FAULT", &status.fault),
        ("CONTROL", &status.control),
    ] {
        let _ = out.write_all(&[key.as_bytes(), b"=", value, b"\n"].concat());
    }
    Ok(())
}

fn led_present_either(device: &Path, system: &Path) -> bool {
    sysfs::led_present(device) || sysfs::led_present(system)
}

fn now() -> i128 {
    match SystemTime::now().duration_since(UNIX_EPOCH) {
        Ok(d) => decide::at(d.as_secs() as i64) + i128::from(d.subsec_nanos()),
        Err(before) => decide::at(0) - before.duration().as_nanos() as i128,
    }
}

fn main() -> ExitCode {
    let args = std::env::args_os().skip(1);
    let flags = match parse_flags(args.map(|a| a.to_string_lossy().into_owned())) {
        Ok(flags) => flags,
        Err(code) => return ExitCode::from(code),
    };
    if flags.check_mode {
        return match check_mode(&flags.agent_status_file, &mut std::io::stdout()) {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => {
                log(&format!("thermoctl-leds: {e}"));
                ExitCode::from(2)
            }
        };
    }
    // Checked once: a device without LEDs must neither loop nor fill the log.
    if !led_present_either(&flags.led_device, &flags.led_system) {
        log(
            "thermoctl-leds: no LED driver present (not a Raspberry Pi, or the gpio-led overlay is not loaded) -- exiting, see docs/specification.md section 23.3",
        );
        return ExitCode::SUCCESS;
    }
    loop {
        apply_once(&flags, now);
        std::thread::sleep(POLL_INTERVAL);
    }
}

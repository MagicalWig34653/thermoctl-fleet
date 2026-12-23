//! thermoctl-watchdog: swaps the agent container between two locally present digests
//! (section 17, 18.3). No network, no registry, no dependency.
//! `-check-mode` only reads and prints the state file and the health report.

mod runtime;
mod state;
#[cfg(test)]
mod tests;
mod watch;

use std::io::Write;
use std::path::Path;
use std::process::ExitCode;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const LOOP_INTERVAL: Duration = Duration::from_secs(5);

/// Like Go's %q for printable ASCII; for log and error messages only.
fn quote(bytes: &[u8]) -> String {
    format!("{:?}", String::from_utf8_lossy(bytes))
}

/// The text Go prints for an operating system error.
fn go_error(e: &std::io::Error) -> String {
    let text = e.to_string();
    let text = text.split(" (os error").next().unwrap_or_default();
    let mut chars = text.chars();
    let first = chars.next().map(|c| c.to_ascii_lowercase());
    first.into_iter().chain(chars).collect()
}

fn log(message: &str) {
    // A closed stderr must not take the watchdog down.
    let _ = writeln!(std::io::stderr(), "{message}");
}

struct Flags {
    file: String,
    health_file: String,
    check_mode: bool,
    bin: String,
    compose: String,
    repo: String,
}

/// The syntax of Go's flag package. `Err` is the exit code.
fn parse_flags(mut args: impl Iterator<Item = String>) -> Result<Flags, u8> {
    let mut flags = Flags {
        file: String::new(),
        health_file: String::new(),
        check_mode: false,
        bin: "docker".into(),
        compose: "/etc/thermoctl-agent/compose.yml".into(),
        repo: "ghcr.io/magicalwig34653/thermoctl-agent".into(),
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
        let slot = match name {
            "check-mode" => {
                flags.check_mode = match value.as_deref() {
                    None | Some("1" | "t" | "T" | "true" | "TRUE" | "True") => true,
                    Some("0" | "f" | "F" | "false" | "FALSE" | "False") => false,
                    _ => return Err(fail(format!("invalid boolean value for -{name}"))),
                };
                continue;
            }
            "file" => &mut flags.file,
            "health-file" => &mut flags.health_file,
            "runtime-bin" => &mut flags.bin,
            "runtime-compose" => &mut flags.compose,
            "runtime-repo" => &mut flags.repo,
            "h" | "help" => return Err(0),
            _ => return Err(fail(format!("flag provided but not defined: -{name}"))),
        };
        *slot = value
            .or_else(|| args.next())
            .ok_or_else(|| fail(format!("flag needs an argument: -{name}")))?;
    }
    Ok(flags)
}

fn check_mode(flags: &Flags, out: &mut impl Write) -> Result<(), String> {
    if flags.file.is_empty() {
        return Err("-file is missing".into());
    }
    let s = state::load_state(Path::new(&flags.file))?;
    let mut line = |key: &str, value: &[u8]| {
        let _ = out.write_all(&[key.as_bytes(), b"=", value, b"\n"].concat());
    };
    line("DESIRED", &s.desired);
    line("PROVEN", &s.proven);
    line("SINCE", s.since.to_string().as_bytes());
    line("ESIM_PREVIOUS_PROFILE", &s.esim_previous_profile);
    line("ESIM_DEADLINE", s.esim_deadline.to_string().as_bytes());
    if flags.health_file.is_empty() {
        return Ok(());
    }
    let health = state::read_health(Path::new(&flags.health_file))?;
    line("HEALTH_TIMESTAMP", health.timestamp.to_string().as_bytes());
    line("HEALTH_DIGEST", &health.digest);
    line("HEALTH_VERSION", &health.version);
    Ok(())
}

struct SystemClock;

impl watch::Clock for SystemClock {
    fn now(&mut self) -> i128 {
        match SystemTime::now().duration_since(UNIX_EPOCH) {
            Ok(d) => watch::at(d.as_secs() as i64) + i128::from(d.subsec_nanos()),
            Err(before) => watch::at(0) - before.duration().as_nanos() as i128,
        }
    }
    fn sleep(&mut self, d: Duration) {
        std::thread::sleep(d);
    }
}

fn main() -> ExitCode {
    let args = std::env::args_os().skip(1);
    let flags = match parse_flags(args.map(|a| a.to_string_lossy().into_owned())) {
        Ok(flags) => flags,
        Err(code) => return ExitCode::from(code),
    };
    if flags.check_mode {
        return match check_mode(&flags, &mut std::io::stdout()) {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => {
                log(&format!("thermoctl-watchdog: {e}"));
                ExitCode::from(2)
            }
        };
    }
    let mut rt = runtime::CliRuntime {
        bin: flags.bin,
        compose: flags.compose,
        repo: flags.repo,
        exec: runtime::exec,
    };
    let (state_file, health_file) = (Path::new(&flags.file), Path::new(&flags.health_file));
    loop {
        match state::load_state(state_file) {
            Err(e) => log(&format!("thermoctl-watchdog: reading state file: {e}")),
            Ok(s) => {
                let stderr = &mut std::io::stderr();
                let pass = watch::reconcile(&mut rt, &s, health_file, &mut SystemClock, stderr);
                if let Err(e) = pass.1 {
                    log(&format!("thermoctl-watchdog: {e}"));
                }
            }
        }
        std::thread::sleep(LOOP_INTERVAL);
    }
}

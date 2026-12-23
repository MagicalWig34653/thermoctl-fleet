//! The command line of `agent.__main__`: the same subcommands, options,
//! defaults and messages.

use std::path::{Path, PathBuf};

use crate::http::Trust;
use crate::registration::{self, DEFAULT_DATA_DIR, DEFAULT_REGISTRATION_FILE, RegisterOptions};
use crate::run::{self, Settings};
use crate::{docker, encryption, maintenance, restore, thermoctl_reader, zigbee_report};

const USAGE: &str = "usage: thermoctl-agent {register,run} [--option value ...]";

const REGISTER_OPTIONS: [&str; 2] = ["registration-file", "data-dir"];
const RUN_OPTIONS: [&str; 17] = [
    "registration-file",
    "data-dir",
    "watchdog-state-file",
    "led-status-file",
    "health-report-file",
    "apartment-id",
    "backup-recipients-file",
    "backup-staging-dir",
    "zigbee-snapshot-file",
    "thermoctl-url",
    "thermoctl-token-file",
    "thermoctl-db-file",
    "zigbee2mqtt-dir",
    "restore-poll-interval-s",
    "restore-staging-dir",
    "restore-mover-status-file",
    "maintenance-public-key",
];

#[derive(Debug)]
pub enum Invocation {
    Register {
        registration_file: PathBuf,
        data_dir: PathBuf,
    },
    Run(Box<Settings>),
}

#[derive(Debug, PartialEq, Eq)]
pub enum Refused {
    /// No subcommand.
    NoCommand,
    Usage(String),
}

struct Options(Vec<(String, String)>);

impl Options {
    fn get(&self, name: &str) -> Option<&str> {
        // The last occurrence wins, as with argparse.
        self.0
            .iter()
            .rev()
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.as_str())
    }

    fn path(&self, name: &str, default: impl AsRef<Path>) -> PathBuf {
        self.get(name)
            .map_or_else(|| default.as_ref().to_path_buf(), PathBuf::from)
    }
}

fn options(arguments: &[String], known: &[&str]) -> Result<Options, Refused> {
    let mut found = Vec::new();
    let mut rest = arguments.iter();
    while let Some(argument) = rest.next() {
        let unknown = || Refused::Usage(format!("unrecognized arguments: {argument}"));
        let option = argument.strip_prefix("--").ok_or_else(unknown)?;
        let (name, inline) = match option.split_once('=') {
            Some((name, value)) => (name, Some(value.to_owned())),
            None => (option, None),
        };
        if !known.contains(&name) {
            return Err(unknown());
        }
        let value = inline
            .or_else(|| rest.next().filter(|next| !next.starts_with("--")).cloned())
            .ok_or_else(|| Refused::Usage(format!("argument --{name}: expected one argument")))?;
        found.push((name.to_owned(), value));
    }
    Ok(Options(found))
}

/// `thermoctl_url` is `$THERMOCTL_URL`, the default for `--thermoctl-url`.
pub fn parse(arguments: &[String], thermoctl_url: Option<String>) -> Result<Invocation, Refused> {
    let Some((command, rest)) = arguments.split_first() else {
        return Err(Refused::NoCommand);
    };
    let data = Path::new(DEFAULT_DATA_DIR);
    match command.as_str() {
        "register" => {
            let options = options(rest, &REGISTER_OPTIONS)?;
            Ok(Invocation::Register {
                registration_file: options.path("registration-file", DEFAULT_REGISTRATION_FILE),
                data_dir: options.path("data-dir", data),
            })
        }
        "run" => {
            let options = options(rest, &RUN_OPTIONS)?;
            let restore_poll_interval_s = match options.get("restore-poll-interval-s") {
                None => restore::DEFAULT_POLL_INTERVAL_S,
                Some(text) => crate::pytext::float(text).ok_or_else(|| {
                    Refused::Usage(format!(
                        "argument --restore-poll-interval-s: invalid float value: '{text}'"
                    ))
                })?,
            };
            Ok(Invocation::Run(Box::new(Settings {
                registration_file: options.path("registration-file", DEFAULT_REGISTRATION_FILE),
                data_dir: options.path("data-dir", data),
                watchdog_state_path: options.path(
                    "watchdog-state-file",
                    "/var/lib/thermoctl-watchdog/state.env",
                ),
                led_status_path: options
                    .path("led-status-file", "/run/thermoctl-agent/led-status.env"),
                health_report_path: options
                    .path("health-report-file", "/run/thermoctl-agent/health.env"),
                apartment_id: options.get("apartment-id").map(str::to_owned),
                backup_recipients_file: options.path(
                    "backup-recipients-file",
                    encryption::DEFAULT_RECIPIENTS_FILE,
                ),
                backup_staging_dir: options.path("backup-staging-dir", data.join("backup-staging")),
                zigbee_snapshot_path: options
                    .path("zigbee-snapshot-file", zigbee_report::DEFAULT_SNAPSHOT_PATH),
                thermoctl_url: options
                    .get("thermoctl-url")
                    .map(str::to_owned)
                    .or(thermoctl_url)
                    .unwrap_or_else(|| thermoctl_reader::DEFAULT_THERMOCTL_URL.to_owned()),
                thermoctl_token_file: options
                    .get("thermoctl-token-file")
                    .filter(|value| !value.is_empty())
                    .map(PathBuf::from),
                thermoctl_db_path: options
                    .path("thermoctl-db-file", "/var/lib/thermoctl/thermoctl.db"),
                zigbee2mqtt_dir: options.path("zigbee2mqtt-dir", "/var/lib/zigbee2mqtt"),
                restore_poll_interval_s,
                restore_staging_dir: options
                    .path("restore-staging-dir", data.join("pending-restore")),
                restore_mover_status_path: options.path(
                    "restore-mover-status-file",
                    "/var/lib/thermoctl-restore-mover/status.json",
                ),
                maintenance_public_key_path: options.path(
                    "maintenance-public-key",
                    maintenance::DEFAULT_PUBLIC_KEY_PATH,
                ),
                trust: Trust::System,
                docker_socket: docker::DEFAULT_DOCKER_SOCKET.into(),
            })))
        }
        other => Err(Refused::Usage(format!(
            "argument command: invalid choice: '{other}' (choose from register, run)"
        ))),
    }
}

/// The process's work; returns its exit status.
pub fn main(arguments: &[String], thermoctl_url: Option<String>) -> u8 {
    match parse(arguments, thermoctl_url) {
        Err(Refused::NoCommand) => {
            eprintln!(
                "thermoctl-agent: choose register or run. Run `python -m agent register` to \
                 register this device, or see docs/STATUS.md for the implementation status."
            );
            1
        }
        Err(Refused::Usage(message)) => {
            eprintln!("{USAGE}\nthermoctl-agent: error: {message}");
            2
        }
        Ok(Invocation::Register {
            registration_file,
            data_dir,
        }) => {
            match registration::register(&registration_file, &data_dir, &RegisterOptions::default())
            {
                Ok(outcome) if outcome.already_registered => {
                    println!(
                        "thermoctl-agent: already registered -- an agent token is already stored."
                    );
                    0
                }
                Ok(_) => {
                    println!("thermoctl-agent: registration complete, agent token stored.");
                    0
                }
                Err(error) => {
                    eprintln!("thermoctl-agent: registration failed: {error}");
                    1
                }
            }
        }
        Ok(Invocation::Run(settings)) => match run::run(&settings) {
            Ok(()) => 0,
            Err(error) => {
                eprintln!("thermoctl-agent: {error}");
                1
            }
        },
    }
}

//! The running agent: `loop.run` and `__main__._run_agent`. One thread per
//! periodic task, each with its own client; the command loop stays here.

use std::fmt;
use std::ops::ControlFlow;
use std::path::PathBuf;
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use fleet_protocol::AgentRegistrationFile;
use jiff::Timestamp;

use crate::backup::{self, BackupConfig};
use crate::commands::{self, ChannelError, ChannelOptions, Item, ReportError};
use crate::control_probe::ProbeClient;
use crate::docker::Docker;
use crate::endpoints::FleetConnection;
use crate::execute::{self, Context, Outcome};
use crate::heartbeat::{HEARTBEAT_BUFFER_FILENAME, HeartbeatReporter, ReporterSettings};
use crate::http::{self, Client, Trust};
use crate::maintenance::{self, Executor, Sources};
use crate::reconcile::{self, Inputs, Reconciler};
use crate::restore::{self, RestoreTargets};
use crate::safe_io::StateError;
use crate::sync::{AgentLock, Event};
use crate::token_rotation::RotationError;
use crate::{reauth_backoff, registration, sources, state, token_rotation, zigbee_report};

pub const AGENT_VERSION: &str = "0.1.0-dev";

const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(120);
const HEALTH_REPORT_INTERVAL: Duration = Duration::from_secs(30);
const PATH_TICK_S: f64 = 5.0;

#[derive(Debug, Clone)]
pub struct Settings {
    pub registration_file: PathBuf,
    pub data_dir: PathBuf,
    pub watchdog_state_path: PathBuf,
    pub led_status_path: PathBuf,
    pub health_report_path: PathBuf,
    pub apartment_id: Option<String>,
    pub backup_recipients_file: PathBuf,
    pub backup_staging_dir: PathBuf,
    pub zigbee_snapshot_path: PathBuf,
    pub thermoctl_url: String,
    pub thermoctl_token_file: Option<PathBuf>,
    pub thermoctl_db_path: PathBuf,
    pub zigbee2mqtt_dir: PathBuf,
    pub restore_poll_interval_s: f64,
    pub restore_staging_dir: PathBuf,
    pub restore_mover_status_path: PathBuf,
    pub maintenance_public_key_path: PathBuf,
    pub trust: Trust,
    pub docker_socket: PathBuf,
}

#[derive(Debug)]
pub enum RunError {
    NotRegistered,
    ReauthRequired,
    Rotation(String),
    Auth,
    UnsafeState,
    /// The detail stays out of the message: it can contain credentials.
    Failed(String),
}

impl fmt::Display for RunError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotRegistered => {
                formatter.write_str("run requires registration; run python -m agent register.")
            }
            Self::ReauthRequired => formatter.write_str(
                "token re-authentication already attempted once; refusing to retry again (or \
                 the apartment id could not be determined; pass --apartment-id). Check that a \
                 tenant change is actually pending for this apartment.",
            ),
            Self::Rotation(error) => {
                write!(formatter, "token re-authentication failed: {error}")
            }
            Self::Auth => {
                formatter.write_str("command authorization refused; token revoked or invalid.")
            }
            Self::UnsafeState => formatter.write_str(
                "refusing to run -- the agent's own state file is a symlink or not a regular \
                 file; fix it by hand before retrying.",
            ),
            Self::Failed(_) => {
                formatter.write_str("run failed; check local configuration and state files.")
            }
        }
    }
}

impl std::error::Error for RunError {}

impl From<StateError> for RunError {
    fn from(error: StateError) -> Self {
        match error {
            StateError::Unsafe(_) => Self::UnsafeState,
            other => Self::Failed(other.to_string()),
        }
    }
}

fn failed(error: impl fmt::Display) -> RunError {
    RunError::Failed(error.to_string())
}

/// Builds the client for one thread, on the active fleet path.
struct Clients {
    connection: Option<Arc<FleetConnection>>,
    address: String,
    trust: Trust,
}

impl Clients {
    fn build(&self, token: &str) -> Result<Client, RunError> {
        let client = match &self.connection {
            Some(connection) => Client::following(connection.clone()),
            None => Client::new(&self.address, self.trust.clone()),
        }
        .map_err(failed)?;
        client.set_bearer(Some(token));
        Ok(client)
    }
}

fn spawn(name: &str, body: impl FnOnce() + Send + 'static) -> Result<(), RunError> {
    thread::Builder::new()
        .name(name.to_owned())
        .spawn(body)
        .map(drop)
        .map_err(failed)
}

/// Sets every stop event when the command loop ends.
#[derive(Default)]
struct Stops(Vec<Arc<Event>>);

impl Stops {
    fn add(&mut self) -> Arc<Event> {
        let event = Arc::new(Event::new());
        self.0.push(event.clone());
        event
    }
}

impl Drop for Stops {
    fn drop(&mut self) {
        for event in &self.0 {
            event.set();
        }
    }
}

/// Runs until a command asks the process to stop (`Ok`) or the fleet refuses
/// it. A rotated token is renewed once per process.
pub fn run(settings: &Settings) -> Result<(), RunError> {
    let token_path = registration::token_path(&settings.data_dir);
    if std::fs::symlink_metadata(&token_path).is_ok_and(|found| !found.is_file()) {
        return Err(RunError::UnsafeState);
    }
    let mut token = registration::load_token(&settings.data_dir)
        .map_err(failed)?
        .filter(|token| !token.is_empty())
        .ok_or(RunError::NotRegistered)?;
    let text = std::fs::read_to_string(&settings.registration_file).map_err(failed)?;
    let config: AgentRegistrationFile = serde_json::from_str(&text).map_err(failed)?;

    let mut path_stops = Stops::default();
    let connection = match &config.fallback_fleet_address {
        None => None,
        Some(fallback) => {
            let connection = FleetConnection::from_addresses(
                &config.fleet_address,
                Some(fallback),
                settings.trust.clone(),
            )
            .map_err(failed)?;
            connection.select_initial_path();
            let (checked, stop) = (connection.clone(), path_stops.add());
            spawn("fleet-path-maintenance", move || {
                checked.run_maintenance(&stop, PATH_TICK_S);
            })?;
            Some(connection)
        }
    };
    let clients = Clients {
        connection,
        address: config.fleet_address.clone(),
        trust: settings.trust.clone(),
    };
    let backoff_path = settings.data_dir.join("reauth_backoff");
    let client = clients.build(&token)?;
    let mut maintenance = maintenance_executor(settings, &config, &token)?;
    let mut reauthenticated = false;
    loop {
        match session(settings, &clients, &client, &token, maintenance.as_mut()) {
            Err(SessionError::ReauthRequired) => {}
            Err(SessionError::Run(error)) => return Err(error),
            Ok(()) => return Ok(()),
        }
        let apartment = apartment_id(settings, &token);
        let Some(apartment) = apartment.filter(|_| !reauthenticated) else {
            if reauthenticated {
                reauth_backoff::record_failure(&backoff_path, Timestamp::now())?;
            }
            return Err(RunError::ReauthRequired);
        };
        reauthenticated = true;
        reauth_backoff::wait_if_needed(&backoff_path, Timestamp::now(), &mut |seconds| {
            thread::sleep(Duration::try_from_secs_f64(seconds).unwrap_or_default());
        });
        match token_rotation::reauthenticate(&apartment, &settings.data_dir, &client, &token) {
            Ok(new_token) => token = new_token,
            Err(RotationError::Refused(error)) => {
                reauth_backoff::record_failure(&backoff_path, Timestamp::now())?;
                return Err(RunError::Rotation(error));
            }
            // Every failure waits before the next try, a lost connection too.
            Err(RotationError::Failed(error)) => {
                reauth_backoff::record_failure(&backoff_path, Timestamp::now())?;
                return Err(failed(error));
            }
        }
        reauth_backoff::record_success(&backoff_path)?;
        client.set_bearer(Some(&token));
    }
}

/// `--apartment-id` if given, else from the stored token.
fn apartment_id(settings: &Settings, token: &str) -> Option<String> {
    settings
        .apartment_id
        .clone()
        .filter(|id| !id.is_empty())
        .or_else(|| registration::apartment_id_from_token(token))
}

enum SessionError {
    ReauthRequired,
    Run(RunError),
}

impl<E: Into<RunError>> From<E> for SessionError {
    fn from(error: E) -> Self {
        Self::Run(error.into())
    }
}

fn heartbeat_reporter(
    settings: &Settings,
    clients: &Clients,
    token: &str,
) -> Result<Option<Arc<HeartbeatReporter>>, RunError> {
    let Some(apartment) = apartment_id(settings, token) else {
        warning!("No apartment id: heartbeats are not sent.");
        return Ok(None);
    };
    let connection = clients.connection.clone();
    Ok(Some(Arc::new(HeartbeatReporter::new(ReporterSettings {
        client: clients.build(token)?,
        apartment,
        agent_version: AGENT_VERSION.to_owned(),
        thermoctl_url: settings.thermoctl_url.clone(),
        thermoctl_token_file: thermoctl_token_file(settings),
        buffer_path: settings.data_dir.join(HEARTBEAT_BUFFER_FILENAME),
        sys_root: "/sys".into(),
        proc_root: "/proc".into(),
        data_path: "/var/lib/thermoctl".into(),
        fleet_path: Box::new(move || connection.as_ref().map(|path| path.report())),
    }))))
}

/// The verification key comes from a local file, never from fleet. A missing
/// or unusable key still builds the executor: every request is then answered
/// with `not_configured`.
fn maintenance_executor(
    settings: &Settings,
    config: &AgentRegistrationFile,
    token: &str,
) -> Result<Option<Executor>, RunError> {
    let named = settings.apartment_id.clone().filter(|id| !id.is_empty());
    let apartment = named.or_else(|| {
        registration::pinned_apartment_id(&settings.data_dir, token).unwrap_or_else(|error| {
            warning!("Apartment id not readable: {error}");
            None
        })
    });
    let Some(apartment) = apartment else {
        warning!("Maintenance access is off: the token does not name this device's apartment.");
        return Ok(None);
    };
    let address = http::parse_fleet_address(&config.fleet_address).map_err(failed)?;
    let public_key = maintenance::load_public_key(&settings.maintenance_public_key_path)?;
    let mut sources = Sources::new(settings.data_dir.clone());
    sources.agent_version = Some(AGENT_VERSION.to_owned());
    sources.zigbee_snapshot_path = Some(settings.zigbee_snapshot_path.clone());
    sources.docker_socket = settings.docker_socket.clone();
    sources.fleet_host = address
        .host_str()
        .map(|host| host.trim_matches(['[', ']']).to_owned());
    sources.fleet_port = address
        .port_or_known_default()
        .filter(|port| *port != 0)
        .unwrap_or(443);
    sources.trust = settings.trust.clone();
    // The probe goes to the local thermoctl with the heartbeat's token file.
    sources.probe = Some(ProbeClient {
        base_url: settings.thermoctl_url.clone(),
        token_file: thermoctl_token_file(settings),
    });
    Ok(Some(Executor::new(
        apartment,
        public_key,
        settings.data_dir.join(maintenance::STATE_FILENAME),
        settings.data_dir.join("agent.log"),
        sources,
    )))
}

fn thermoctl_token_file(settings: &Settings) -> PathBuf {
    settings.thermoctl_token_file.clone().unwrap_or_else(|| {
        settings
            .data_dir
            .join(crate::thermoctl_reader::THERMOCTL_TOKEN_FILENAME)
    })
}

/// The health report the watchdog reads, and its `proven` advance.
pub fn health_report_tick(settings: &Settings) {
    let Some(repo) = sources::allowed_source("agent") else {
        return;
    };
    let container = state::container_name("agent").unwrap_or_default();
    let own_digest = match Docker::new(&settings.docker_socket) {
        Ok(docker) => docker.current_repo_digest(container, repo),
        Err(error) => {
            warning!("run_health_report_loop: writing the health report failed. {error}");
            None
        }
    };
    if let Some(digest) = &own_digest
        && let Err(error) =
            state::report_health(&settings.health_report_path, digest, AGENT_VERSION)
    {
        warning!("run_health_report_loop: writing the health report failed. {error}");
    }
    if let Err(error) = state::maybe_advance_proven(
        &settings.watchdog_state_path,
        Timestamp::now(),
        own_digest.as_deref(),
    ) {
        warning!("run_health_report_loop: advancing 'proven' failed. {error}");
    }
}

/// `loop.run`: starts the periodic threads and works through the commands.
fn session(
    settings: &Settings,
    clients: &Clients,
    client: &Client,
    token: &str,
    mut maintenance: Option<&mut Executor>,
) -> Result<(), SessionError> {
    let data_dir = &settings.data_dir;
    let executed_path = data_dir.join("executed_command_ids");
    let bookmark_path = data_dir.join("commands_last_event_id");
    let outbox_path = data_dir.join("commands_outbox.json");
    let held_path = data_dir.join("desired_state_held");
    let failed_path = data_dir.join("desired_state_failed_rollback");

    let heartbeat = heartbeat_reporter(settings, clients, token)?;
    let mut executed = state::load_executed_ids(&executed_path)?;
    // The image never passes `--apartment-id`.
    let backup_config = apartment_id(settings, token).map(|apartment_id| BackupConfig {
        apartment_id,
        agent_version: AGENT_VERSION.to_owned(),
        staging_dir: settings.backup_staging_dir.clone(),
        thermoctl_db_path: settings.thermoctl_db_path.clone(),
        zigbee2mqtt_dir: settings.zigbee2mqtt_dir.clone(),
        recipients_file: settings.backup_recipients_file.clone(),
        watchdog_state_path: Some(settings.watchdog_state_path.clone()),
    });
    let context = Context {
        watchdog_state_path: settings.watchdog_state_path.clone(),
        local_log_path: data_dir.join("agent.log"),
        backup: backup_config.clone(),
        client: Some(Arc::new(clients.build(token)?)),
        docker_socket: settings.docker_socket.clone(),
        agent_lock: Arc::new(AgentLock::default()),
        heartbeat: heartbeat.clone(),
    };
    let mut stops = Stops::default();

    if let Some(config) = backup_config {
        let (client, stop) = (clients.build(token)?, stops.add());
        let lock = context.agent_lock.clone();
        spawn("thermoctl-agent-daily-backup", move || {
            backup::run_daily_scheduler(&client, &config, &stop, &lock);
        })?;
    }

    let targets = RestoreTargets {
        data_dir: data_dir.clone(),
        thermoctl_db_path: settings.thermoctl_db_path.clone(),
        zigbee2mqtt_dir: settings.zigbee2mqtt_dir.clone(),
        staging_dir: settings.restore_staging_dir.clone(),
        mover_status_path: settings.restore_mover_status_path.clone(),
    };
    let interval = Duration::try_from_secs_f64(settings.restore_poll_interval_s)
        .ok()
        .filter(|interval| !interval.is_zero())
        .unwrap_or(Duration::from_secs_f64(restore::DEFAULT_POLL_INTERVAL_S));
    let (restore_client, stop) = (clients.build(token)?, stops.add());
    spawn("thermoctl-agent-restore-poll", move || {
        restore::run_poll_loop(&restore_client, &targets, interval, &stop);
    })?;

    let (health_settings, stop) = (settings.clone(), stops.add());
    spawn("thermoctl-agent-health-report", move || {
        while !stop.is_set() {
            health_report_tick(&health_settings);
            stop.wait(HEALTH_REPORT_INTERVAL);
        }
    })?;

    let trigger = Arc::new(Event::new());
    let mut reconciler = Reconciler::new(
        Context {
            client: Some(Arc::new(clients.build(token)?)),
            heartbeat: None,
            ..context.clone()
        },
        held_path.clone(),
        data_dir.join("pending_swap.json"),
        failed_path.clone(),
        Inputs::default(),
    );
    let (stop, triggered) = (stops.add(), trigger.clone());
    spawn("thermoctl-agent-desired-state-reconcile", move || {
        reconciler.run(reconcile::DEFAULT_INTERVAL, &stop, &triggered);
    })?;

    if let Some(reporter) = heartbeat {
        let stop = stops.add();
        spawn("thermoctl-agent-heartbeat", move || {
            while !stop.is_set() {
                if let Err(error) = reporter.report() {
                    warning!(
                        "Heartbeat failed; trying again in {} s. {error}",
                        HEARTBEAT_INTERVAL.as_secs()
                    );
                }
                stop.wait(HEARTBEAT_INTERVAL);
            }
        })?;
    }

    let (zigbee_client, stop) = (clients.build(token)?, stops.add());
    let snapshot = settings.zigbee_snapshot_path.clone();
    spawn("thermoctl-agent-zigbee-report", move || {
        zigbee_report::report_loop(&zigbee_client, &snapshot, &stop);
    })?;

    let led = &settings.led_status_path;
    let mut on_contact = |ok: bool| {
        state::report_led_status(led, ok).map_err(channel_state)?;
        if ok {
            commands::flush_outbox(client, &outbox_path)
                .map_err(|error| ChannelError::State(error.to_string()))?;
        }
        Ok(())
    };
    let mut state_error = None;
    let mut handle = |item: Item| {
        let outcome = match item {
            Item::Maintenance(request) => {
                match maintenance.as_deref_mut() {
                    Some(executor) => {
                        maintenance::report_result(client, &executor.handle(&request));
                    }
                    None => {
                        info!("Maintenance request ignored: maintenance access is not set up.");
                    }
                }
                return Ok(ControlFlow::Continue(()));
            }
            Item::DesiredState(event) => {
                reconcile::accept_desired_state(&event, &held_path, &failed_path, &trigger)
                    .map(|()| Outcome::default())
            }
            Item::Rejected { id, reason } => execute::handle_rejected(
                id.as_deref(),
                &reason,
                &mut executed,
                &context,
                &executed_path,
            ),
            Item::Command(command) => execute::execute_command(
                &command,
                &mut executed,
                &context,
                &executed_path,
                Timestamp::now(),
            ),
        }
        .map_err(|error| {
            let message = error.to_string();
            state_error = Some(error);
            ChannelError::State(message)
        })?;
        if let Some(result) = &outcome.result {
            match commands::report_result(client, result, &outbox_path) {
                Ok(()) => {}
                Err(ReportError::Refused(error)) => warning!(
                    "Reporting command result for '{}' was refused ({error}); continuing.",
                    result.id
                ),
                Err(error) => return Err(ChannelError::State(error.to_string())),
            }
        }
        Ok(if outcome.exit_after_report {
            ControlFlow::Break(())
        } else {
            ControlFlow::Continue(())
        })
    };
    let options = ChannelOptions {
        fallback_poll_interval_s: commands::DEFAULT_FALLBACK_POLL_INTERVAL_S,
        sleep: &|seconds| {
            thread::sleep(Duration::try_from_secs_f64(seconds).unwrap_or_default());
        },
    };
    let received = commands::receive_commands(
        client,
        &bookmark_path,
        &options,
        &mut on_contact,
        &mut handle,
    );
    match received {
        Ok(()) => Ok(()),
        Err(ChannelError::Auth(_)) => {
            state::report_led_status(led, false)?;
            Err(SessionError::Run(RunError::Auth))
        }
        Err(ChannelError::ReauthRequired(_)) => Err(SessionError::ReauthRequired),
        Err(ChannelError::State(message)) => Err(match state_error {
            Some(error) => error.into(),
            None => SessionError::Run(RunError::Failed(message)),
        }),
    }
}

fn channel_state(error: StateError) -> ChannelError {
    ChannelError::State(error.to_string())
}

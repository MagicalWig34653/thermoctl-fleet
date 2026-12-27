//! Reconciling the four containers toward the desired state (section 13;
//! `reconcile_desired_state` and `_DesiredStateReconciler` in `agent/loop.py`).
//! Every check is made here: a local pre-check that fails closed, a backup, a
//! digest from a source named in this program, and a rollback on its own.

use std::path::{Path, PathBuf};
use std::time::Duration;

use fleet_protocol::desired_state::ServiceState;
use fleet_protocol::{
    DesiredState, DesiredStateEvent, DesiredStateOutcomeReport, TimeOfDay, Z2mExternalConfig,
};
use jiff::Zoned;

use crate::backup::{self, BackupConfig};
use crate::docker::STEADY_WITHOUT_HEALTHCHECK_S;
use crate::docker::{Docker, DockerError};
use crate::execute::Context;
use crate::http::{Client, Request};
use crate::safe_io::StateError;
use crate::sources::{allowed_source, digest_is_well_formed, image_repo_matches_source};
use crate::state::{self, FailedRollback, PendingSwap, RECONCILE_SERVICE_ORDER, container_name};
use crate::sync::Event;
use crate::thermoctl_reader::{DiskUsage, read_disk_usage};
use crate::{gateway_config, pytext};

pub const DEFAULT_INTERVAL: Duration = Duration::from_secs(600);
const HEALTH_DEADLINE_S: f64 = 900.0;
const HEALTH_POLL_INTERVAL_S: f64 = 5.0;
const MIN_FREE_DISK_PERCENT: f64 = 20.0;
const ALREADY_DESIRED: &str = "already at the desired revision.";

type Reader<T> = Box<dyn Fn() -> T + Send + Sync>;

/// The local inputs of a reconcile pass. The defaults are production: thermoctl
/// has no health or temperature source yet, so both read "unknown", and the
/// pre-check rejects on that.
pub struct Inputs {
    pub health_deadline_s: f64,
    pub poll_interval_s: f64,
    pub sleep: Box<dyn Fn(f64) + Send + Sync>,
    /// Local time: the update window is meant at the apartment.
    pub now: Reader<Zoned>,
    pub health: Reader<Option<String>>,
    pub outdoor_temp_c: Reader<Option<f64>>,
    pub disk_usage: Reader<Option<DiskUsage>>,
    pub z2m_hosts_release_path: PathBuf,
}

impl Default for Inputs {
    fn default() -> Self {
        Self {
            health_deadline_s: HEALTH_DEADLINE_S,
            poll_interval_s: HEALTH_POLL_INTERVAL_S,
            sleep: Box::new(|seconds| {
                std::thread::sleep(Duration::from_secs_f64(seconds.max(0.0)));
            }),
            now: Box::new(Zoned::now),
            health: Box::new(|| None),
            outdoor_temp_c: Box::new(|| None),
            disk_usage: Box::new(|| read_disk_usage(Path::new("/"))),
            z2m_hosts_release_path: PathBuf::from(gateway_config::DEFAULT_HOSTS_RELEASE_PATH),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReconcileOutcome {
    pub successful: bool,
    pub reason: String,
    pub service: Option<String>,
    /// A real swap ran and did not come up: this digest is not tried again.
    pub rolled_back_unhealthy: bool,
    /// The agent handed itself to the watchdog and must now stop.
    pub self_stop_required: bool,
}

fn outcome(successful: bool, reason: impl Into<String>, service: Option<&str>) -> ReconcileOutcome {
    ReconcileOutcome {
        successful,
        reason: reason.into(),
        service: service.map(str::to_owned),
        rolled_back_unhealthy: false,
        self_stop_required: false,
    }
}

fn unhealthy(reason: String, service: &str) -> ReconcileOutcome {
    ReconcileOutcome {
        rolled_back_unhealthy: true,
        ..outcome(false, reason, Some(service))
    }
}

fn service_state<'a>(desired: &'a DesiredState, service: &str) -> Option<&'a ServiceState> {
    let services = &desired.services;
    match service {
        "thermoctl" => Some(&services.thermoctl),
        "zigbee2mqtt" => Some(&services.zigbee2mqtt),
        "mosquitto" => Some(&services.mosquitto),
        "agent" => Some(&services.agent),
        _ => None,
    }
}

/// A window may cross midnight.
pub fn within_window(
    now: jiff::civil::Time,
    from: jiff::civil::Time,
    until: jiff::civil::Time,
) -> bool {
    if from <= until {
        from <= now && now <= until
    } else {
        now >= from || now <= until
    }
}

fn iso_time(time: jiff::civil::Time) -> String {
    let base = format!(
        "{:02}:{:02}:{:02}",
        time.hour(),
        time.minute(),
        time.second()
    );
    match time.subsec_nanosecond() / 1000 {
        0 => base,
        micros => format!("{base}.{micros:06}"),
    }
}

/// An offset cannot be compared with local time; the Python agent fails too.
fn local(time: &TimeOfDay) -> Result<jiff::civil::Time, String> {
    match time.offset_minutes() {
        None => Ok(time.time()),
        Some(_) => Err("the update window must be given in local time".into()),
    }
}

/// The first failing condition, before anything is backed up or pulled.
pub fn precheck(
    desired: &DesiredState,
    pilot_mode: bool,
    now: jiff::civil::Time,
    inputs: &Inputs,
) -> Result<Option<String>, String> {
    if !pilot_mode {
        return Ok(Some(
            "pilot_mode is not set for this apartment -- desired-state reconciliation stays \
             inactive until it is (owner decision 2026-09-28, docs/specification.md section 13)."
                .into(),
        ));
    }
    let health = (inputs.health)();
    if health.as_deref() != Some("ok") {
        let read = health.map_or_else(|| "None".to_owned(), |health| pytext::repr(&health));
        return Ok(Some(format!(
            "thermoctl control health could not be confirmed (read: {read}) -- fail-closed \
             rejection, 'unknown' never counts as fine (owner decision 2026-09-28)."
        )));
    }
    let Some(temperature) = (inputs.outdoor_temp_c)() else {
        return Ok(Some(
            "outdoor temperature could not be read -- fail-closed rejection, 'unknown' never \
             counts as fine (owner decision 2026-09-28)."
                .into(),
        ));
    };
    let threshold = desired.window.not_below_outdoor_temp_c;
    if temperature < threshold {
        return Ok(Some(format!(
            "outdoor temperature {temperature:?}C is below the update threshold {threshold:?}C."
        )));
    }
    let (from, until) = (local(&desired.window.from_)?, local(&desired.window.until)?);
    if !within_window(now, from, until) {
        return Ok(Some(format!(
            "current local time {} is outside the update window {}-{}.",
            iso_time(now),
            iso_time(from),
            iso_time(until)
        )));
    }
    let Some(disk) = (inputs.disk_usage)().filter(|disk| disk.total_bytes > 0) else {
        return Ok(Some("free disk space could not be read.".into()));
    };
    let free = disk.free_bytes as f64 / disk.total_bytes as f64 * 100.0;
    if free <= MIN_FREE_DISK_PERCENT {
        return Ok(Some(format!(
            "free disk space {free:.1}% is at or below the required \
             {MIN_FREE_DISK_PERCENT:.0}%."
        )));
    }
    Ok(None)
}

/// The first service whose running digest differs from the desired one.
fn select_service(desired: &DesiredState, docker: &Docker) -> Option<&'static str> {
    RECONCILE_SERVICE_ORDER.into_iter().find(|service| {
        let (Some(wanted), Some(repo), Some(container)) = (
            service_state(desired, service),
            allowed_source(service),
            container_name(service),
        ) else {
            return false;
        };
        docker.current_repo_digest(container, repo).as_deref() != Some(&wanted.digest)
    })
}

/// `Config.Env` and the mount destinations.
fn env_and_mounts(
    docker: &Docker,
    container: &str,
) -> Result<(Vec<String>, Vec<String>), DockerError> {
    let found = docker.inspect(container)?;
    let strings = |values: &serde_json::Value, key: Option<&str>| {
        values
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|value| key.map_or(value, |key| &value[key]).as_str())
            .map(str::to_owned)
            .collect()
    };
    Ok((
        strings(&found["Config"]["Env"], None),
        strings(&found["Mounts"], Some("Destination")),
    ))
}

fn gateway_drifted(desired: &DesiredState, docker: &Docker) -> bool {
    let Some(config) = &desired.z2m_external else {
        return false;
    };
    env_and_mounts(docker, "thermoctl").is_ok_and(|(env, _)| {
        !gateway_config::same_env(
            &gateway_config::managed_env_of(&env),
            &gateway_config::managed_env(config),
        )
    })
}

/// What one pass works with.
pub struct Pass<'a> {
    pub docker: &'a Docker,
    pub inputs: &'a Inputs,
    pub backup: &'a BackupConfig,
    pub client: &'a Client,
    pub context: &'a Context,
    pub pending_swap_path: &'a Path,
}

fn local_state(error: StateError) -> String {
    error.to_string()
}

impl Pass<'_> {
    fn now_s(&self) -> f64 {
        (self.inputs.now)().timestamp().as_microsecond() as f64 / 1e6
    }

    fn rejected(&self, reason: String, service: Option<&str>) -> ReconcileOutcome {
        self.context
            .log(&format!("reconcile_desired_state rejected: {reason}"));
        outcome(false, reason, service)
    }

    /// `false` once the deadline has passed without the container being healthy.
    /// Until `settle_until_s` a container that has only just started still gets its
    /// steady period, also past the deadline.
    fn wait_healthy(&self, container: &str, deadline_s: f64, settle_until_s: f64) -> bool {
        loop {
            if self.docker.healthy(container) == Some(true) {
                return true;
            }
            if self.now_s() >= deadline_s
                && (self.now_s() >= settle_until_s || !self.docker.still_settling(container))
            {
                return false;
            }
            (self.inputs.sleep)(self.inputs.poll_interval_s);
        }
    }

    /// Waits for a swap already made, from the moment it was made, so that a
    /// restarted agent does not grant a new deadline.
    /// Gets `container` running `digest` again: from the kept container if
    /// there is one, else by starting the current one if it already is that
    /// digest, else by creating it anew. `false` if that failed.
    fn roll_back(&self, container: &str, repo: &str, digest: &str) -> bool {
        let kept = Docker::previous_name(container);
        let runs =
            |name: &str| self.docker.current_repo_digest(name, repo).as_deref() == Some(digest);
        let kept_digest = match self.docker.exists(&kept) {
            Ok(false) => None,
            Ok(true) => match self.docker.current_repo_digest(&kept, repo) {
                Some(found) => Some(found),
                // There is a kept container, but it cannot be read right now.
                None => return false,
            },
            Err(_) => return false,
        };
        let done = if kept_digest.as_deref() == Some(digest) {
            self.docker.restore(container)
        } else if runs(container) {
            self.docker.start(container)
        } else {
            self.docker
                .recreate(container, &format!("{repo}@{digest}"), None)
                .and_then(|()| self.docker.remove(&kept))
        };
        done.is_ok()
    }

    /// Removes the kept container; only then is the swap over.
    fn confirm_swap(&self, container: &str) -> Result<(), String> {
        match self.docker.remove(&Docker::previous_name(container)) {
            Ok(()) => self.clear_swap(),
            Err(error) => {
                warning!("Removing the previous {container} container failed ({error}).");
                Ok(())
            }
        }
    }

    fn clear_swap(&self) -> Result<(), String> {
        state::save_pending_swap(self.pending_swap_path, None).map_err(local_state)
    }

    /// The record is written before the swap starts, so it may also describe
    /// one that was cut off in the middle. It stays until the swap is confirmed
    /// or rolled back.
    fn finish_swap(&self, swap: &PendingSwap) -> Result<ReconcileOutcome, String> {
        // Container and repository come from this program, never from the file.
        let (Some(container), Some(repo)) =
            (container_name(&swap.service), allowed_source(&swap.service))
        else {
            return Err("pending swap record names an unknown service".into());
        };
        let PendingSwap {
            service,
            previous_digest,
            new_digest,
            since,
        } = swap;
        let interrupted = self.docker.missing(container)
            || (previous_digest != new_digest
                && self.docker.missing(&Docker::previous_name(container))
                && self.docker.current_repo_digest(container, repo).as_ref()
                    == Some(previous_digest));
        if interrupted {
            let mut reason = format!("{service}: the swap to {new_digest} was interrupted.");
            if self.roll_back(container, repo, previous_digest) {
                self.clear_swap()?;
                reason.push_str(&format!(" {previous_digest} is running again."));
            } else {
                reason.push_str(" Rollback itself also failed -- manual intervention required.");
            }
            self.context
                .log(&format!("reconcile_desired_state: {reason}"));
            return Ok(outcome(false, reason, Some(service)));
        }
        // A cut between creating and starting leaves the new container stopped.
        if let Err(error) = self.docker.start(container) {
            warning!("Starting {container} failed ({error}); judged by its health.");
        }
        // A resumed swap may be past its deadline while its container has only just
        // started (reboot): it gets one steady period from now, once.
        let settle_until =
            self.now_s() + STEADY_WITHOUT_HEALTHCHECK_S as f64 + self.inputs.poll_interval_s;
        if self.wait_healthy(
            container,
            since + self.inputs.health_deadline_s,
            settle_until,
        ) {
            self.confirm_swap(container)?;
            self.context
                .log(&format!("{service}: {new_digest} confirmed healthy."));
            return Ok(outcome(true, "swap confirmed healthy.", Some(service)));
        }
        let mut reason = format!(
            "{service}: {new_digest} did not report healthy within {:.0}s -- rolling back to \
             {previous_digest}.",
            self.inputs.health_deadline_s
        );
        if self.roll_back(container, repo, previous_digest) {
            self.clear_swap()?;
        } else {
            reason.push_str(" Rollback itself also failed -- manual intervention required.");
        }
        self.context
            .log(&format!("reconcile_desired_state: {reason}"));
        Ok(unhealthy(reason, service))
    }

    fn roll_back_gateway(
        &self,
        (container, repo, digest): (&str, &str, &str),
        mut reason: String,
        was_unhealthy: bool,
    ) -> Result<ReconcileOutcome, String> {
        if self.roll_back(container, repo, digest) {
            self.clear_swap()?;
            if !was_unhealthy {
                reason.push_str(" Rolled back to the previous environment.");
            }
        } else {
            reason.push_str(" Rollback itself also failed -- manual intervention required.");
        }
        self.context
            .log(&format!("reconcile_desired_state: {reason}"));
        Ok(unhealthy(reason, container))
    }

    /// Re-creates thermoctl with the same image and the new gateway settings,
    /// and goes back if it does not come up.
    fn gateway(
        &self,
        desired: &DesiredState,
        config: &Z2mExternalConfig,
    ) -> Result<ReconcileOutcome, String> {
        const SERVICE: &str = "thermoctl";
        let (env, mounts) = match env_and_mounts(self.docker, SERVICE) {
            Ok(found) => found,
            Err(error) => {
                return Ok(self.rejected(
                    format!("{SERVICE}: container could not be inspected ({error})."),
                    Some(SERVICE),
                ));
            }
        };
        let target = gateway_config::managed_env(config);
        if gateway_config::same_env(&gateway_config::managed_env_of(&env), &target) {
            return Ok(outcome(true, ALREADY_DESIRED, None));
        }
        let release = &self.inputs.z2m_hosts_release_path;
        if let Err(error) = gateway_config::check_config(config, &mounts, release) {
            return Ok(self.rejected(
                format!("{SERVICE}: external Zigbee2MQTT configuration rejected: {error}"),
                Some(SERVICE),
            ));
        }
        let Some(repo) = allowed_source(SERVICE) else {
            return Ok(self.rejected(format!("{SERVICE}: no image source."), Some(SERVICE)));
        };
        let digest = desired.services.thermoctl.digest.as_str();
        let image = format!("{repo}@{digest}");
        let started = self.now_s();
        let deadline = started + self.inputs.health_deadline_s;
        let merged = gateway_config::merge_env(&env, &target);
        // Same digest twice: an image-preserving swap, recorded like any other
        // so that a restart or power cut in the middle is noticed.
        let swap = PendingSwap {
            service: SERVICE.to_owned(),
            previous_digest: digest.to_owned(),
            new_digest: digest.to_owned(),
            since: started,
        };
        state::save_pending_swap(self.pending_swap_path, Some(&swap)).map_err(local_state)?;
        if let Err(error) = self.docker.recreate(SERVICE, &image, Some(&merged)) {
            let reason = format!(
                "{SERVICE}: applying the external Zigbee2MQTT configuration failed ({error})."
            );
            return self.roll_back_gateway((SERVICE, repo, digest), reason, false);
        }
        self.context.log(&format!(
            "{SERVICE}: external Zigbee2MQTT configuration applied, waiting up to {:.0}s for \
             health.",
            self.inputs.health_deadline_s
        ));
        if self.wait_healthy(SERVICE, deadline, deadline) {
            self.confirm_swap(SERVICE)?;
            self.context.log(&format!(
                "{SERVICE}: gateway configuration confirmed healthy."
            ));
            return Ok(outcome(
                true,
                "gateway configuration applied, healthy.",
                Some(SERVICE),
            ));
        }
        let reason = format!(
            "{SERVICE}: did not report healthy within {:.0}s after the external Zigbee2MQTT \
             configuration -- rolling back to the previous environment.",
            self.inputs.health_deadline_s
        );
        self.roll_back_gateway((SERVICE, repo, digest), reason, true)
    }

    /// The agent never swaps itself: the checked digest goes to the watchdog.
    fn hand_to_watchdog(&self, digest: &str) -> Result<ReconcileOutcome, String> {
        const SERVICE: &str = "agent";
        let path = &self.context.watchdog_state_path;
        // `proven` is the watchdog's way back, so without it nothing is handed over.
        let Some((desired, proven)) = state::read_watchdog_state(path) else {
            return Ok(self.rejected(
                format!(
                    "{SERVICE}: the current watchdog state file is missing or incomplete -- \
                     refusing to hand off a new digest without a known-good 'proven' to carry \
                     forward (fail closed, section 22.5)."
                ),
                Some(SERVICE),
            ));
        };
        // Already tried and rolled back by the watchdog: this process runs
        // `proven` although `desired` still names the digest.
        let running = allowed_source(SERVICE)
            .and_then(|repo| self.docker.current_repo_digest("thermoctl-agent", repo));
        if desired == digest && running.as_deref() == Some(&proven) && proven != digest {
            let reason = format!(
                "{SERVICE}: digest {digest} was already handed to the watchdog and rolled back \
                 to {proven} (this process is running that rollback target, not the \
                 still-desired digest) -- not retried automatically; a new revision is required."
            );
            self.context
                .log(&format!("reconcile_desired_state rejected: {reason}"));
            return Ok(unhealthy(reason, SERVICE));
        }
        state::report_watchdog_state(path, digest, Some(&proven)).map_err(local_state)?;
        self.context.log(&format!(
            "agent: handed digest {digest} to the watchdog for self-swap."
        ));
        Ok(ReconcileOutcome {
            self_stop_required: true,
            ..outcome(
                true,
                "pulled, verified, handed off to the watchdog.",
                Some(SERVICE),
            )
        })
    }

    /// One pass: finish a pending swap, or change at most one thing.
    pub fn reconcile(
        &self,
        desired: &DesiredState,
        pilot_mode: bool,
    ) -> Result<ReconcileOutcome, String> {
        if let Some(swap) = state::load_pending_swap(self.pending_swap_path).map_err(local_state)? {
            return self.finish_swap(&swap);
        }
        let now = (self.inputs.now)();
        if let Some(reason) = precheck(desired, pilot_mode, now.time(), self.inputs)? {
            return Ok(self.rejected(reason, None));
        }
        let Some(service) = select_service(desired, self.docker) else {
            return Ok(match &desired.z2m_external {
                Some(config) => self.gateway(desired, config)?,
                None => outcome(true, ALREADY_DESIRED, None),
            });
        };
        let (Some(wanted), Some(repo), Some(container)) = (
            service_state(desired, service),
            allowed_source(service),
            container_name(service),
        ) else {
            return Err("unknown service".into());
        };
        let digest = wanted.digest.as_str();
        if !digest_is_well_formed(digest) {
            return Ok(self.rejected(
                format!(
                    "{service}: digest {} is not a plain sha256 digest -- refusing to pull \
                     (security principle 2).",
                    pytext::repr(digest)
                ),
                Some(service),
            ));
        }
        if !image_repo_matches_source(service, &wanted.image) {
            return Ok(self.rejected(
                format!(
                    "{service}: image {} does not match the hard-coded source {} -- refusing \
                     to pull (security principle 2).",
                    pytext::repr(&wanted.image),
                    pytext::repr(repo)
                ),
                Some(service),
            ));
        }
        if let Err(error) =
            backup::create_and_upload(self.client, self.backup, true, now.timestamp())
        {
            return Ok(self.rejected(
                format!(
                    "{service}: backup before update failed ({error}) -- aborting, no change \
                     made."
                ),
                Some(service),
            ));
        }
        if let Err(error) = self.docker.pull(repo, digest) {
            return Ok(self.rejected(
                format!("{service}: pulling {repo}@{digest} failed ({error}) -- old state stays."),
                Some(service),
            ));
        }
        if !self.docker.verify_pulled(repo, digest) {
            return Ok(self.rejected(
                format!(
                    "{service}: pulled image's RepoDigests does not contain {repo}@{digest} -- \
                     aborting, old state stays."
                ),
                Some(service),
            ));
        }
        if service == "agent" {
            return self.hand_to_watchdog(digest);
        }
        let Some(previous) = self.docker.current_repo_digest(container, repo) else {
            return Ok(self.rejected(
                format!(
                    "{service}: current running digest could not be determined -- refusing to \
                     swap without a rollback target."
                ),
                Some(service),
            ));
        };
        let swap = PendingSwap {
            service: service.to_owned(),
            previous_digest: previous.clone(),
            new_digest: digest.to_owned(),
            since: now.timestamp().as_microsecond() as f64 / 1e6,
        };
        state::save_pending_swap(self.pending_swap_path, Some(&swap)).map_err(local_state)?;
        if let Err(error) = self
            .docker
            .recreate(container, &format!("{repo}@{digest}"), None)
        {
            let mut reason = format!("{service}: swapping the container failed ({error}).");
            if self.roll_back(container, repo, &previous) {
                self.clear_swap()?;
                reason.push_str(&format!(" Rolled back to {previous}."));
            } else {
                reason.push_str(" Rollback itself also failed -- manual intervention required.");
            }
            self.context
                .log(&format!("reconcile_desired_state: {reason}"));
            return Ok(outcome(false, reason, Some(service)));
        }
        self.context.log(&format!(
            "{service}: swapped to {digest}, waiting up to {:.0}s for health.",
            self.inputs.health_deadline_s
        ));
        self.finish_swap(&swap)
    }
}

/// The only caller of a pass in the running agent. It keeps what was last
/// reported and which revision has converged.
pub struct Reconciler {
    pub context: Context,
    pub held_state_path: PathBuf,
    pub pending_swap_path: PathBuf,
    pub failed_rollback_path: PathBuf,
    pub inputs: Inputs,
    /// Ends the whole process: the watchdog waits for that.
    pub self_stop: Box<dyn Fn() + Send>,
    last_reported: Option<(u64, ReconcileOutcome)>,
    converged: Option<u64>,
}

impl Reconciler {
    pub fn new(
        context: Context,
        held_state_path: PathBuf,
        pending_swap_path: PathBuf,
        failed_rollback_path: PathBuf,
        inputs: Inputs,
    ) -> Self {
        Self {
            context,
            held_state_path,
            pending_swap_path,
            failed_rollback_path,
            inputs,
            self_stop: Box::new(|| std::process::exit(0)),
            last_reported: None,
            converged: None,
        }
    }

    /// Reports only what changed. Not buffered: the local log is the record.
    fn report(&mut self, revision: u64, outcome: &ReconcileOutcome) {
        let same = self.last_reported.as_ref().is_some_and(|(last, old)| {
            *last == revision
                && (old.successful, &old.reason, &old.service)
                    == (outcome.successful, &outcome.reason, &outcome.service)
        });
        let Some(client) = self.context.client.as_ref().filter(|_| !same) else {
            return;
        };
        let report = DesiredStateOutcomeReport {
            revision,
            successful: outcome.successful,
            reason: outcome.reason.clone(),
            service: outcome.service.clone(),
        };
        match serde_json::to_string(&report) {
            Ok(body) => {
                match client.send(Request::post("/v1/desired-state/result").json(body)) {
                    Ok(response) if response.status == 204 => {}
                    Ok(response) => warning!(
                        "Desired-state outcome report was refused: {}",
                        response.status
                    ),
                    Err(error) => {
                        warning!("Reporting desired-state outcome failed ({error}); not retried.");
                    }
                }
                self.last_reported = Some((revision, outcome.clone()));
            }
            Err(error) => warning!("The desired-state outcome cannot be reported: {error}"),
        }
    }

    /// One attempt at whatever is held.
    pub fn attempt(&mut self) -> Result<(), String> {
        let lock = self.context.agent_lock.clone();
        let _guard = lock.lock();
        let Some(held) = state::load_held_desired_state(&self.held_state_path) else {
            return Ok(());
        };
        let DesiredStateEvent {
            desired_state: desired,
            pilot_mode,
        } = held;
        let revision = desired.revision;
        let docker = Docker::new(&self.context.docker_socket).map_err(|error| error.to_string())?;

        if self.converged == Some(revision) {
            // Inactive means no engine call at all.
            if !pilot_mode
                || (select_service(&desired, &docker).is_none()
                    && !gateway_drifted(&desired, &docker))
            {
                return Ok(());
            }
            self.converged = None;
        }

        // A digest already rolled back would otherwise be swapped again on
        // every tick.
        // An unfinished swap (or rollback) is settled first: otherwise a failed
        // rollback would never be retried.
        if !self.pending_swap_path.exists()
            && let Some(blocked) = state::load_failed_rollback(&self.failed_rollback_path)
            && blocked.revision == revision
            && service_state(&desired, &blocked.service)
                .is_some_and(|wanted| wanted.digest == blocked.digest)
        {
            let reason = format!(
                "{}: digest {} was already rolled back as unhealthy for this revision -- not \
                 retried automatically; a new revision is required.",
                blocked.service, blocked.digest
            );
            let result = outcome(false, reason, Some(&blocked.service));
            self.report(revision, &result);
            return Ok(());
        }

        let result = match (&self.context.backup, &self.context.client) {
            (Some(backup), Some(client)) => Pass {
                docker: &docker,
                inputs: &self.inputs,
                backup,
                client,
                context: &self.context,
                pending_swap_path: &self.pending_swap_path,
            }
            .reconcile(&desired, pilot_mode)?,
            _ => outcome(
                false,
                "backup_config is not configured on this agent (no --apartment-id at startup) \
                 -- desired-state reconciliation is disabled.",
                None,
            ),
        };

        if result.rolled_back_unhealthy
            && let Some(service) = &result.service
            && let Some(wanted) = service_state(&desired, service)
        {
            let record = FailedRollback {
                revision,
                service: service.clone(),
                digest: wanted.digest.clone(),
            };
            state::save_failed_rollback(&self.failed_rollback_path, Some(&record))
                .map_err(local_state)?;
        }
        if result.successful && result.service.is_none() {
            self.converged = Some(revision);
        }
        self.report(revision, &result);
        // Reported first, then stopped.
        if result.self_stop_required {
            (self.self_stop)();
        }
        Ok(())
    }

    /// Retries what is held, at once when `trigger` is set.
    pub fn run(&mut self, interval: Duration, stop: &Event, trigger: &Event) {
        while !stop.is_set() {
            if let Err(error) = self.attempt() {
                warning!("Desired-state reconcile iteration failed: {error}");
            }
            trigger.wait(interval);
            trigger.clear();
        }
    }
}

/// Takes over a delivered desired state. Only a newer revision replaces the
/// held one; the reconciler's own thread does the work.
pub fn accept_desired_state(
    event: &DesiredStateEvent,
    held_state_path: &Path,
    failed_rollback_path: &Path,
    trigger: &Event,
) -> Result<(), StateError> {
    let revision = event.desired_state.revision;
    if let Some(held) = state::load_held_desired_state(held_state_path)
        && revision <= held.desired_state.revision
    {
        if revision < held.desired_state.revision {
            info!(
                "Ignoring desired-state revision {revision} (holding newer {}).",
                held.desired_state.revision
            );
        }
        return Ok(());
    }
    state::save_held_desired_state(held_state_path, event)?;
    state::save_failed_rollback(failed_rollback_path, None)?;
    trigger.set();
    Ok(())
}

//! Start-up and the background loops (`fleet/app.py`'s lifespan).

use std::future::Future;
use std::net::SocketAddr;
use std::time::Duration;

use tokio::net::TcpListener;
use tokio::sync::{mpsc, watch};

use crate::api::{self, AppState, Inner};
use crate::auth::password;
use crate::blobs::BlobRoot;
use crate::config::{ServerConfig, seconds};
use crate::crypto;
use crate::db::{Database, DatabaseUrl};
use crate::jobs;
use crate::notify;
use crate::settings::{self, Env, SettingsError};
use crate::store::Store;
use crate::time::Micros;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Job {
    Alarms,
    BackupRetention,
    DataRetention,
    LogRetention,
    RestorePurge,
    BundleRetention,
    Rollouts,
}

impl Job {
    pub const ALL: [Job; 7] = [
        Job::Alarms,
        Job::BackupRetention,
        Job::DataRetention,
        Job::LogRetention,
        Job::RestorePurge,
        Job::BundleRetention,
        Job::Rollouts,
    ];

    pub fn name(self) -> &'static str {
        match self {
            Job::Alarms => "alarms",
            Job::BackupRetention => "backup-retention",
            Job::DataRetention => "data-retention",
            Job::LogRetention => "log-retention",
            Job::RestorePurge => "restore-purge",
            Job::BundleRetention => "bundle-retention",
            Job::Rollouts => "rollouts",
        }
    }

    fn interval(self, env: &Env) -> Result<Duration, SettingsError> {
        let (name, default) = match self {
            Job::Alarms => ("FLEET_ALARM_CHECK_INTERVAL_S", 60.0),
            Job::BackupRetention => ("FLEET_BACKUP_RETENTION_INTERVAL_S", 3600.0),
            Job::DataRetention => ("FLEET_RETENTION_INTERVAL_S", 3600.0),
            Job::LogRetention => ("FLEET_LOG_RETENTION_CHECK_INTERVAL_S", 3600.0),
            Job::RestorePurge => return Ok(Duration::from_secs(60)),
            Job::BundleRetention => ("FLEET_DIAGNOSTIC_BUNDLE_RETENTION_CHECK_INTERVAL_S", 3600.0),
            Job::Rollouts => ("FLEET_ROLLOUT_WORKER_INTERVAL_S", 60.0),
        };
        // A zero interval would spin.
        Ok(seconds(env, name, default)?.max(Duration::from_millis(100)))
    }
}

/// Everything a job or a request needs.
#[derive(Clone)]
pub struct Context {
    pub store: Store,
    pub env: Env,
    pub backups: BlobRoot,
    pub bundles: BlobRoot,
}

impl Context {
    pub async fn connect(env: Env) -> Result<Self, SettingsError> {
        let url = env
            .non_empty("FLEET_DATABASE_URL")
            .ok_or_else(|| SettingsError("FLEET_DATABASE_URL is not set.".to_owned()))?;
        let database = Database::connect(&DatabaseUrl::parse(url)?).await?;
        Ok(Self {
            store: Store::new(database),
            backups: BlobRoot::from_env(&env, "FLEET_BACKUP_STORAGE_DIR"),
            bundles: BlobRoot::from_env(&env, "FLEET_DIAGNOSTIC_BUNDLE_STORAGE_DIR"),
            env,
        })
    }

    /// One run of one job, at the given time.
    pub async fn run_job(&self, job: Job, now: Micros) -> Result<(), SettingsError> {
        let (store, env) = (&self.store, &self.env);
        match job {
            Job::Alarms => jobs::alarm_check(store, env, now).await,
            Job::BackupRetention => jobs::backup_retention(store, &self.backups).await,
            Job::DataRetention => jobs::data_retention(store, env, now).await,
            Job::LogRetention => jobs::log_retention(store, env, now).await,
            Job::RestorePurge => jobs::restore_purge(store, now).await,
            Job::BundleRetention => jobs::bundle_retention(store, env, &self.bundles, now).await,
            Job::Rollouts => jobs::rollout_step(store, now).await,
        }
    }
}

/// On a blocking thread, as `asyncio.to_thread` does: a job does file and
/// channel work that must not hold up requests.
async fn run_and_log(context: Context, job: Job) {
    let runtime = tokio::runtime::Handle::current();
    let result =
        tokio::task::spawn_blocking(move || runtime.block_on(context.run_job(job, Micros::now())))
            .await;
    match result {
        Ok(Ok(())) => {}
        Ok(Err(error)) => tracing::error!(job = job.name(), %error, "Background job failed"),
        Err(_) => tracing::error!(job = job.name(), "Background job crashed"),
    }
}

/// Serves until `stop` resolves. Every start rotates the command epoch, so
/// that a restored database cannot reuse a resume point; a configuration that
/// could only fail later fails here.
pub async fn serve(
    context: Context,
    listener: TcpListener,
    stop: impl Future<Output = ()> + Send + 'static,
) -> Result<(), SettingsError> {
    let config = ServerConfig::from_env(&context.env)?;
    context.store.rotate_epoch(Micros::now()).await?;
    if context.store.has_ui_users().await? {
        settings::check_keys(&context.env)?;
    }
    notify::configured(&context.store, &context.env, true).await?;

    let (stopping, stopped) = watch::channel(false);
    let mut loops = Vec::new();
    // Closes once every job has had its first run (each drops its sender).
    let (first_run, mut first_runs) = mpsc::channel::<()>(1);
    for job in Job::ALL {
        let first_run = first_run.clone();
        let interval = job.interval(&context.env)?;
        let context = context.clone();
        loops.push(tokio::spawn(async move {
            run_and_log(context.clone(), job).await;
            drop(first_run);
            loop {
                tokio::time::sleep(interval).await;
                run_and_log(context.clone(), job).await;
            }
        }));
    }
    drop(first_run);
    tokio::spawn(async move {
        let _ = first_runs.recv().await;
        // The forwarded Python tests wait for this line (parity/forward.py).
        tracing::info!("Startup jobs finished.");
    });
    // Before the first request: made on demand, it would cost that one twice.
    let unknown_name_hash = crypto::token_urlsafe::<32>()
        .ok()
        .and_then(|random| password::hash(&random))
        .ok_or_else(|| SettingsError("password hashing failed".to_owned()))?;
    let state = AppState::new(Inner {
        unknown_name_hash,
        store: context.store,
        config,
        env: context.env.clone(),
        backups: context.backups,
        bundles: context.bundles,
        shutdown: stopped,
    });
    let app = api::router(state).into_make_service_with_connect_info::<SocketAddr>();
    let result = axum::serve(listener, app)
        .with_graceful_shutdown(async move {
            stop.await;
            let _ = stopping.send(true);
        })
        .await;
    for task in loops {
        task.abort();
    }
    result.map_err(|error| SettingsError(format!("server failed: {}", error.kind())))
}

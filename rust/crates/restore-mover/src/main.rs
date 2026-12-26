//! thermoctl-restore-mover (section 15.3): moves a restore the agent has staged into the live
//! data directories, only if no operational data exists there yet. No network.
//!
//! This program is the security boundary, not the agent: it re-checks that the live store is
//! empty, takes only three known file names, refuses every symlink and hard link under
//! staging, and reaches staging through directory descriptors opened once. Each file is
//! hashed and copied from one descriptor into a temporary file in its destination directory;
//! nothing is renamed until all of them verified. A journal written before the first rename
//! lets a later run finish an interrupted move.

mod gopath;
mod journal;
mod manifest;
mod staging;
mod status;
#[cfg(test)]
mod tests;
mod validate;

use std::ffi::OsString;
use std::fs::File;
use std::io::{ErrorKind, Write};
use std::os::fd::OwnedFd;
use std::os::unix::ffi::OsStringExt;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::{SystemTime, UNIX_EPOCH};

use journal::{Journal, JournalFile};
use manifest::Manifest;
use staging::StagingRoot;
use validate::Prepared;

/// The closed set of status file details. Nothing else ever reaches that file.
pub mod detail {
    pub const APPLIED: &str = "applied";
    pub const LIVE_STORE_NOT_EMPTY: &str = "live operational data store is not empty";
    pub const MANIFEST_MALFORMED: &str = "staged manifest is malformed";
    pub const MANIFEST_TOO_LARGE: &str = "staged manifest exceeds the maximum allowed size";
    pub const UNSAFE_STAGING: &str = "staging directory is unsafe (symlink or not a directory)";
    pub const UNSAFE_DESTINATION: &str =
        "destination directory is unsafe (symlink or not a directory)";
    pub const UNEXPECTED_ENTRY: &str =
        "staging directory contains an entry not listed in the manifest";
    pub const UNKNOWN_FILE_NAME: &str = "manifest names a file outside the known set";
    pub const UNSAFE_PATH: &str =
        "manifest path is unsafe (absolute, escapes staging, or not clean)";
    pub const FILE_MISSING: &str = "a file named in the manifest is missing from staging";
    pub const NOT_REGULAR_FILE: &str = "a file named in the manifest is not a regular file";
    pub const HARD_LINKED_FILE: &str = "a file named in the manifest has more than one hard link";
    pub const FILE_TOO_LARGE: &str = "a staged file exceeds the maximum allowed size";
    pub const SIZE_MISMATCH: &str = "staged file size does not match the manifest";
    pub const HASH_MISMATCH: &str = "staged file sha256 does not match the manifest";
    pub const DESTINATION_MISSING: &str = "destination directory does not exist";
    pub const DESTINATION_WRITE: &str = "destination could not be written (full or read-only)";
    pub const PARTIAL_MOVE: &str = "move failed partway; remaining files left staged";
    pub const JOURNAL_WRITE_FAILED: &str = "could not persist the pre-rename journal";
}

#[derive(Debug)]
pub enum Error {
    Unsafe(&'static str),
    NotRegular,
    HardLinked,
    NotFound,
    /// For the log only.
    Io(String),
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Error::Unsafe(detail) => detail,
            Error::NotRegular => "not a regular file",
            Error::HardLinked => "more than one hard link",
            Error::NotFound => "no such file or directory",
            Error::Io(message) => message,
        })
    }
}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        match e.kind() {
            ErrorKind::NotFound => Error::NotFound,
            _ => Error::Io(e.to_string()),
        }
    }
}

impl From<rustix::io::Errno> for Error {
    fn from(e: rustix::io::Errno) -> Self {
        std::io::Error::from(e).into()
    }
}

fn detail_of(e: &Error, fallback: &'static str) -> &'static str {
    match e {
        Error::Unsafe(detail) => detail,
        _ => fallback,
    }
}

pub struct Targets {
    pub thermoctl_db: PathBuf,
    pub zigbee2mqtt_dir: PathBuf,
}

pub struct Config {
    pub staging_dir: PathBuf,
    pub thermoctl_db: PathBuf,
    pub zigbee2mqtt_dir: PathBuf,
    pub status_file: PathBuf,
    /// Root-owned, never inside the agent-writable staging directory.
    pub journal_file: PathBuf,
}

/// lstat, then open with O_NOFOLLOW, then check the descriptor itself.
fn open_regular_no_follow(path: &Path) -> Result<(File, u64), Error> {
    if !std::fs::symlink_metadata(path)?.is_file() {
        return Err(Error::NotRegular);
    }
    use rustix::fs::{Mode, OFlags};
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let fd: OwnedFd = rustix::fs::open(path, flags, Mode::empty())?;
    let file = File::from(fd);
    let info = file.metadata()?;
    if !info.is_file() {
        return Err(Error::NotRegular);
    }
    Ok((file, info.len()))
}

/// False for anything missing or not a real directory.
fn is_dir_no_symlink(path: &Path) -> Result<bool, Error> {
    match std::fs::symlink_metadata(path) {
        Ok(info) => Ok(info.is_dir()),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.into()),
    }
}

/// None if the path does not exist.
fn stat(path: &Path) -> Result<Option<std::fs::Metadata>, Error> {
    match std::fs::metadata(path) {
        Ok(info) => Ok(Some(info)),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}

/// Every live path this program can write, spelled like the destinations in the journal.
fn known_live_paths(targets: &Targets) -> [PathBuf; 3] {
    let z2m = |name: &str| gopath::join(&targets.zigbee2mqtt_dir, name);
    [
        targets.thermoctl_db.clone(),
        z2m("database.db"),
        z2m("coordinator_backup.json"),
    ]
}

/// The same definition of "empty" as `agent/restore.py` (a shared contract), and the
/// authoritative one. Anything that cannot be checked counts as not empty.
fn live_store_is_empty(targets: &Targets) -> Result<bool, Error> {
    let [db, z2m @ ..] = known_live_paths(targets);
    if stat(&db)?.is_some_and(|info| info.len() != 0) {
        return Ok(false);
    }
    for path in z2m {
        if stat(&path)?.is_some() {
            return Ok(false);
        }
    }
    Ok(true)
}

fn sync_dir(dir: &Path) -> std::io::Result<()> {
    File::open(dir)?.sync_all()
}

fn fsync_dir(dir: &Path, warn: &dyn Fn(&str)) {
    if let Err(e) = sync_dir(dir) {
        let dir = dir.display();
        warn(&format!(
            "thermoctl-restore-mover: fsyncing {dir} failed: {e}"
        ));
    }
}

/// Renames the verified temporary files into place; (renamed, total). Stops at the first
/// failure and removes the temporary files that are left.
fn finalize_all(prepared: &[Prepared], warn: &dyn Fn(&str)) -> (usize, usize) {
    let mut touched: Vec<PathBuf> = Vec::new();
    for (renamed, one) in prepared.iter().enumerate() {
        if let Err(e) = std::fs::rename(&one.temp, &one.destination) {
            let (from, to) = (one.temp.display(), one.destination.display());
            warn(&format!(
                "thermoctl-restore-mover: renaming {from} to {to} failed: {e}"
            ));
            validate::cleanup_prepared(&prepared[renamed..]);
            return (renamed, prepared.len());
        }
        let dir = gopath::dir(&one.destination);
        if !touched.contains(&dir) {
            touched.push(dir);
        }
    }
    for dir in &touched {
        fsync_dir(dir, warn);
    }
    (prepared.len(), prepared.len())
}

/// Removes what was copied and the manifest, never the staging directory itself.
fn remove_staging_contents(sr: &mut StagingRoot, manifest: &Manifest) -> Result<(), Error> {
    let context = |what: &str, e: Error| Error::Io(format!("removing {what}: {e}"));
    for entry in &manifest.files {
        sr.remove_entry(&entry.path)
            .map_err(|e| context(&format!("staged file {}", entry.path), e))?;
    }
    if manifest.files.iter().any(|f| f.path.contains('/')) {
        sr.remove_zigbee_dir()
            .map_err(|e| context("staging subdirectory zigbee2mqtt", e))?;
    }
    sr.remove_manifest()
        .map_err(|e| context("manifest manifest.json", e))
}

fn write_outcome(
    cfg: &Config,
    warn: &dyn Fn(&str),
    now: &dyn Fn() -> i64,
    backup_id: &str,
    why: &str,
) {
    let result = if why == detail::APPLIED {
        "success"
    } else {
        "failure"
    };
    let status = status::Status {
        backup_id,
        result,
        detail: why,
        timestamp: now(),
    };
    if let Err(e) = status::write_status_file(&cfg.status_file, &status) {
        let path = cfg.status_file.display();
        warn(&format!(
            "thermoctl-restore-mover: writing status file {path}: {e}"
        ));
    }
}

/// Empties staging and reports success. The data is in place: a failed cleanup is logged,
/// never reported as a failed restore.
fn clean_up_and_finish(
    cfg: &Config,
    warn: &dyn Fn(&str),
    now: &dyn Fn() -> i64,
    sr: &mut StagingRoot,
    manifest: &Manifest,
) {
    if let Err(e) = remove_staging_contents(sr, manifest) {
        warn(&format!(
            "thermoctl-restore-mover: {e} (data already moved; staging left behind for manual cleanup)"
        ));
    }
    finish(cfg, warn, now, &manifest.backup_id);
}

/// Reports success first and removes the journal last: as long as the journal exists, a run
/// that was cut off reports again.
fn finish(cfg: &Config, warn: &dyn Fn(&str), now: &dyn Fn() -> i64, backup_id: &str) {
    write_outcome(cfg, warn, now, backup_id, detail::APPLIED);
    match std::fs::remove_file(&cfg.journal_file) {
        Err(e) if e.kind() != ErrorKind::NotFound => {
            let path = cfg.journal_file.display();
            warn(&format!(
                "thermoctl-restore-mover: removing journal {path}: {e} (data already moved; harmless leftover)"
            ));
        }
        _ => {}
    }
}

/// The journal, if everything it names is in place: only the cleanup was cut off.
fn finished_journal(cfg: &Config) -> Option<Journal> {
    journal::read_journal(&cfg.journal_file).filter(journal::everything_in_place)
}

/// Exit code 0: nothing to do, or applied. 1: every refusal and failure.
fn run(cfg: &Config, warn: &dyn Fn(&str), now: &dyn Fn() -> i64) -> i32 {
    let outcome = |backup_id: &str, why: &str| {
        write_outcome(cfg, warn, now, backup_id, why);
        i32::from(why != detail::APPLIED)
    };
    let mut sr = match StagingRoot::open(&cfg.staging_dir) {
        Ok(Some(sr)) => sr,
        Ok(None) => return 0,
        Err(e) => {
            let dir = cfg.staging_dir.display();
            warn(&format!(
                "thermoctl-restore-mover: opening staging directory {dir}: {e}"
            ));
            return outcome("", detail_of(&e, detail::UNSAFE_STAGING));
        }
    };
    let (manifest, bytes) = match manifest::parse_manifest(&mut sr) {
        Ok(Some(found)) => found,
        // No manifest: nothing pending, and no status, unless the last run was cut off right
        // after removing the manifest: then the result was never reported.
        Ok(None) => {
            if let Some(journal) = finished_journal(cfg) {
                finish(cfg, warn, now, &journal.backup_id);
            }
            return 0;
        }
        Err(Error::Unsafe(detail::MANIFEST_TOO_LARGE)) => {
            return outcome("", detail::MANIFEST_TOO_LARGE);
        }
        Err(_) => return outcome("", detail::MANIFEST_MALFORMED),
    };
    let id = manifest.backup_id.as_str();
    let manifest_sha256 = journal::sha256_hex(&bytes);
    let targets = Targets {
        thermoctl_db: cfg.thermoctl_db.clone(),
        zigbee2mqtt_dir: cfg.zigbee2mqtt_dir.clone(),
    };
    match live_store_is_empty(&targets) {
        Ok(true) => {}
        Ok(false) => {
            let journal = &cfg.journal_file;
            if !journal::can_resume_finalize(journal, &manifest, &manifest_sha256, &targets) {
                return outcome(id, detail::LIVE_STORE_NOT_EMPTY);
            }
            if finished_journal(cfg).is_some() {
                // Cut off during the cleanup: staged files may already be gone.
                clean_up_and_finish(cfg, warn, now, &mut sr, &manifest);
                return 0;
            }
            warn(&format!(
                "thermoctl-restore-mover: live store matches this program's own journal for backup {id}; resuming the interrupted finalize"
            ));
        }
        Err(e) => {
            warn(&format!(
                "thermoctl-restore-mover: checking live store emptiness: {e}"
            ));
            return outcome(id, detail::LIVE_STORE_NOT_EMPTY);
        }
    }
    let prepared = match validate::validate_all(&mut sr, &manifest, &targets) {
        Ok(prepared) => prepared,
        Err(e) => {
            warn(&format!("thermoctl-restore-mover: validation failed: {e}"));
            return outcome(id, detail_of(&e, detail::UNSAFE_STAGING));
        }
    };
    // Before the first rename.
    let journal = Journal {
        backup_id: id.to_owned(),
        manifest_sha256,
        files: prepared
            .iter()
            .map(|p| JournalFile {
                final_path: gopath::text(&p.destination),
                sha256: p.sha256.clone(),
            })
            .collect(),
    };
    if let Err(e) = journal::write_journal(&cfg.journal_file, &journal) {
        let path = cfg.journal_file.display();
        warn(&format!(
            "thermoctl-restore-mover: writing journal {path}: {e}"
        ));
        validate::cleanup_prepared(&prepared);
        return outcome(id, detail::JOURNAL_WRITE_FAILED);
    }
    let (renamed, total) = finalize_all(&prepared, warn);
    if renamed != total {
        warn(&format!(
            "thermoctl-restore-mover: renamed {renamed}/{total} files before failing; leaving the rest staged"
        ));
        return outcome(id, detail::PARTIAL_MOVE);
    }
    clean_up_and_finish(cfg, warn, now, &mut sr, &manifest);
    0
}

/// The syntax of Go's flag package. `Err` is the exit code.
fn parse_flags(mut args: impl Iterator<Item = OsString>) -> Result<Config, u8> {
    let mut config = Config {
        staging_dir: "/var/lib/thermoctl-agent/pending-restore".into(),
        thermoctl_db: "/var/lib/thermoctl/thermoctl.db".into(),
        zigbee2mqtt_dir: "/var/lib/zigbee2mqtt".into(),
        status_file: "/var/lib/thermoctl-restore-mover/status.json".into(),
        journal_file: "/var/lib/thermoctl-restore-mover/journal.json".into(),
    };
    let fail = |message: String| {
        let _ = writeln!(std::io::stderr(), "{message}");
        2
    };
    while let Some(arg) = args.next() {
        let bytes = arg.clone().into_vec();
        let Some(name) = bytes.strip_prefix(b"-").filter(|n| !n.is_empty()) else {
            break;
        };
        if name == b"-" {
            break;
        }
        let name = name.strip_prefix(b"-").unwrap_or(name);
        if matches!(name.first(), Some(b'-' | b'=')) {
            return Err(fail(format!("bad flag syntax: {}", arg.to_string_lossy())));
        }
        let mut parts = name.splitn(2, |&c| c == b'=');
        let name = String::from_utf8_lossy(parts.next().unwrap_or_default()).into_owned();
        let value = parts.next().map(|v| OsString::from_vec(v.to_vec()));
        let slot = match name.as_str() {
            "staging-dir" => &mut config.staging_dir,
            "thermoctl-db-file" => &mut config.thermoctl_db,
            "zigbee2mqtt-dir" => &mut config.zigbee2mqtt_dir,
            "status-file" => &mut config.status_file,
            "journal-file" => &mut config.journal_file,
            "h" | "help" => return Err(0),
            _ => return Err(fail(format!("flag provided but not defined: -{name}"))),
        };
        *slot = value
            .or_else(|| args.next())
            .ok_or_else(|| fail(format!("flag needs an argument: -{name}")))?
            .into();
    }
    Ok(config)
}

fn main() -> ExitCode {
    let config = match parse_flags(std::env::args_os().skip(1)) {
        Ok(config) => config,
        Err(code) => return ExitCode::from(code),
    };
    let warn = |message: &str| {
        let _ = writeln!(std::io::stderr(), "{message}");
    };
    let now = || {
        let since = SystemTime::now().duration_since(UNIX_EPOCH);
        since.map_or_else(|e| -(e.duration().as_secs() as i64), |d| d.as_secs() as i64)
    };
    ExitCode::from(u8::from(run(&config, &warn, &now) != 0))
}

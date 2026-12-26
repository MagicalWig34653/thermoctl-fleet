//! Validation and copy. A staged file is opened once and hashed while it is copied from that
//! descriptor, so a later swap of its path cannot change what reaches the live directory.

use crate::manifest::{Manifest, ManifestFile, validate_manifest_shape};
use crate::staging::StagingRoot;
use crate::{Error, Targets, detail, gopath};
use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions, Permissions};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt, fchown};
use std::path::{Path, PathBuf};

const MAX_STAGED_FILE_BYTES: u64 = 256 * 1024 * 1024;

/// A verified copy waiting in its destination directory.
pub struct Prepared {
    pub temp: PathBuf,
    pub destination: PathBuf,
    pub sha256: String,
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// A new file with an unpredictable name, mode 0600.
pub fn create_temp_in_dir(dir: &Path) -> std::io::Result<(File, PathBuf)> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true).mode(0o600);
    let mut last = ErrorKind::AlreadyExists.into();
    for _ in 0..8 {
        let mut random = [0; 16];
        File::open("/dev/urandom")?.read_exact(&mut random)?;
        let name = format!(".thermoctl-restore-mover-{}.tmp", hex(&random));
        let path = gopath::join(dir, &name);
        match options.open(&path) {
            Ok(file) => return Ok((file, path)),
            Err(e) if e.kind() == ErrorKind::AlreadyExists => last = e,
            Err(e) => return Err(e),
        }
    }
    Err(last)
}

pub fn cleanup_prepared(prepared: &[Prepared]) {
    for one in prepared {
        let _ = std::fs::remove_file(&one.temp);
    }
}

/// Owner and group of the destination directory, mode 0644, both set on the descriptor: the
/// image does not fix the uids of the services that read these files.
pub fn apply_destination_ownership(file: &File, dir: &Path) -> std::io::Result<()> {
    let info = std::fs::symlink_metadata(dir)?;
    fchown(file, Some(info.uid()), Some(info.gid()))?;
    file.set_permissions(Permissions::from_mode(0o644))
}

/// The manifest and the staging directory must name exactly the same entries.
fn contents_match_manifest(sr: &mut StagingRoot, manifest: &Manifest) -> Result<(), Error> {
    let mut top = vec!["manifest.json"];
    let mut zigbee = Vec::new();
    for entry in &manifest.files {
        match entry.path.split_once('/') {
            None => top.push(&entry.path),
            Some((dir, name)) => {
                top.push(dir);
                zigbee.push(name);
            }
        }
    }
    let unexpected = |found: Vec<Vec<u8>>, allowed: &[&str]| {
        let known = |name: &Vec<u8>| allowed.iter().any(|a| a.as_bytes() == name);
        match found.iter().all(known) {
            true => Ok(()),
            false => Err(Error::Unsafe(detail::UNEXPECTED_ENTRY)),
        }
    };
    unexpected(sr.top_names()?, &top)?;
    if zigbee.is_empty() {
        return Ok(());
    }
    let found = sr.zigbee_names()?;
    unexpected(found.ok_or(Error::Unsafe(detail::UNSAFE_STAGING))?, &zigbee)
}

fn destination(path: &str, targets: &Targets) -> Result<PathBuf, Error> {
    let z2m = &targets.zigbee2mqtt_dir;
    match path {
        "thermoctl.db" => Ok(targets.thermoctl_db.clone()),
        "zigbee2mqtt/database.db" => Ok(gopath::join(z2m, "database.db")),
        "zigbee2mqtt/coordinator_backup.json" => Ok(gopath::join(z2m, "coordinator_backup.json")),
        _ => Err(Error::Unsafe(detail::UNKNOWN_FILE_NAME)),
    }
}

/// Copies and hashes, then checks both against the manifest, syncs and sets ownership.
fn copy_verified(
    source: File,
    mut temp: File,
    entry: &ManifestFile,
    dir: &Path,
) -> Result<String, Error> {
    let not_written = |_| Error::Unsafe(detail::DESTINATION_WRITE);
    let mut source = source.take(MAX_STAGED_FILE_BYTES + 1);
    let mut hash = Sha256::new();
    let mut buffer = vec![0; 32 * 1024];
    let mut written = 0;
    loop {
        let n = match source.read(&mut buffer) {
            Err(e) if e.kind() == ErrorKind::Interrupted => continue,
            other => other?,
        };
        if n == 0 {
            break;
        }
        temp.write_all(&buffer[..n]).map_err(not_written)?;
        hash.update(&buffer[..n]);
        written += n as u64;
    }
    if written > MAX_STAGED_FILE_BYTES || i64::try_from(written) != Ok(entry.size_bytes) {
        return Err(Error::Unsafe(detail::SIZE_MISMATCH));
    }
    let digest = hex(&hash.finalize());
    if digest != entry.sha256 {
        return Err(Error::Unsafe(detail::HASH_MISMATCH));
    }
    temp.sync_all().map_err(not_written)?;
    apply_destination_ownership(&temp, dir)?;
    Ok(digest)
}

fn prepare(
    sr: &mut StagingRoot,
    entry: &ManifestFile,
    targets: &Targets,
) -> Result<Prepared, Error> {
    let (source, size) = sr.open_entry(&entry.path).map_err(|e| match e {
        Error::NotFound => Error::Unsafe(detail::FILE_MISSING),
        Error::NotRegular => Error::Unsafe(detail::NOT_REGULAR_FILE),
        Error::HardLinked => Error::Unsafe(detail::HARD_LINKED_FILE),
        other => other,
    })?;
    if i64::try_from(size) != Ok(entry.size_bytes) {
        return Err(Error::Unsafe(detail::SIZE_MISMATCH));
    }
    if size > MAX_STAGED_FILE_BYTES {
        return Err(Error::Unsafe(detail::FILE_TOO_LARGE));
    }
    let destination = destination(&entry.path, targets)?;
    let dir = gopath::dir(&destination);
    match std::fs::symlink_metadata(&dir) {
        Ok(info) if info.is_dir() => {}
        Ok(_) => return Err(Error::Unsafe(detail::UNSAFE_DESTINATION)),
        Err(e) if e.kind() == ErrorKind::NotFound => {
            return Err(Error::Unsafe(detail::DESTINATION_MISSING));
        }
        Err(e) => return Err(e.into()),
    }
    let (file, temp) =
        create_temp_in_dir(&dir).map_err(|_| Error::Unsafe(detail::DESTINATION_WRITE))?;
    match copy_verified(source, file, entry, &dir) {
        Ok(sha256) => Ok(Prepared {
            temp,
            destination,
            sha256,
        }),
        Err(e) => {
            let _ = std::fs::remove_file(&temp);
            Err(e)
        }
    }
}

/// All or nothing: on any failure the temporary files made so far are removed again.
pub fn validate_all(
    sr: &mut StagingRoot,
    manifest: &Manifest,
    targets: &Targets,
) -> Result<Vec<Prepared>, Error> {
    validate_manifest_shape(manifest)?;
    contents_match_manifest(sr, manifest)?;
    let mut prepared = Vec::new();
    for entry in &manifest.files {
        match prepare(sr, entry, targets) {
            Ok(one) => prepared.push(one),
            Err(e) => {
                cleanup_prepared(&prepared);
                return Err(e);
            }
        }
    }
    Ok(prepared)
}

//! Hardened access to the agent's own state files (port of `agent/safe_io.py`):
//! no symlink, no FIFO or other special file, atomic writes with an exact mode.

use std::fmt;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};

use rustix::fs::OFlags;

#[derive(Debug)]
pub enum StateError {
    /// A symlink or not a regular file.
    Unsafe(String),
    Io(io::Error),
    /// Not UTF-8.
    NotText(String),
}

impl fmt::Display for StateError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unsafe(message) => formatter.write_str(message),
            Self::Io(error) => write!(formatter, "{error}"),
            Self::NotText(path) => write!(formatter, "{path} is not valid UTF-8"),
        }
    }
}

impl std::error::Error for StateError {}

impl From<io::Error> for StateError {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

fn not_regular(path: &Path) -> StateError {
    StateError::Unsafe(format!(
        "{} is not a regular file -- refusing to use it as an agent state file.",
        path.display()
    ))
}

fn assert_safe_lstat(path: &Path) -> Result<(), StateError> {
    let found = match fs::symlink_metadata(path) {
        Ok(found) => found,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    if found.file_type().is_symlink() {
        return Err(StateError::Unsafe(format!(
            "{} is a symlink -- refusing to use it as an agent state file.",
            path.display()
        )));
    }
    if !found.is_file() {
        return Err(not_regular(path));
    }
    Ok(())
}

/// `O_NOFOLLOW` against a symlink and `O_NONBLOCK` against a FIFO swapped in
/// after the check; the open descriptor is checked once more.
fn open_safe(path: &Path, options: &mut OpenOptions) -> Result<File, StateError> {
    assert_safe_lstat(path)?;
    let flags = OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let file = options
        .mode(0o600)
        .custom_flags(flags.bits() as i32)
        .open(path)?;
    if !file.metadata()?.is_file() {
        return Err(not_regular(path));
    }
    Ok(file)
}

/// `None` if the path does not exist.
fn open_existing(path: &Path) -> Result<Option<File>, StateError> {
    if fs::symlink_metadata(path).is_err() {
        return Ok(None);
    }
    open_safe(path, OpenOptions::new().read(true)).map(Some)
}

pub fn read_text_safe(path: &Path) -> Result<Option<String>, StateError> {
    let Some(mut file) = open_existing(path)? else {
        return Ok(None);
    };
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes)?;
    String::from_utf8(bytes)
        .map(Some)
        .map_err(|_| StateError::NotText(path.display().to_string()))
}

/// At most `limit + 1` bytes, so that "too large" can be told from "fits".
pub fn read_bytes_safe(path: &Path, limit: usize) -> Result<Option<Vec<u8>>, StateError> {
    let Some(file) = open_existing(path)? else {
        return Ok(None);
    };
    let mut bytes = Vec::new();
    file.take(limit as u64 + 1).read_to_end(&mut bytes)?;
    Ok(Some(bytes))
}

/// `false`, nothing written, for an unsafe path.
pub fn append_bytes_safe(path: &Path, data: &[u8]) -> io::Result<bool> {
    let Ok(mut file) = open_safe(path, OpenOptions::new().append(true).create(true)) else {
        return Ok(false);
    };
    file.write_all(data)?;
    Ok(true)
}

/// Puts the names in `path` on disk: without it a power cut can undo a rename.
pub fn fsync_directory(path: &Path) -> io::Result<()> {
    let flags = OFlags::DIRECTORY.bits() as i32;
    OpenOptions::new()
        .read(true)
        .custom_flags(flags)
        .open(path)?
        .sync_all()
}

/// The temporary file next to `path`, cleared of a torn leftover: the process
/// id repeats in a container.
pub(crate) fn temporary_for(path: &Path) -> io::Result<PathBuf> {
    let mut name = path.file_name().unwrap_or_default().to_os_string();
    name.push(format!(".tmp-{}", std::process::id()));
    let temporary = path.with_file_name(name);
    match fs::remove_file(&temporary) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error),
        _ => Ok(temporary),
    }
}

/// The directory of `path`, `.` for a bare file name.
pub(crate) fn parent_of(path: &Path) -> &Path {
    path.parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .unwrap_or(Path::new("."))
}

pub fn write_bytes_safe(path: &Path, data: &[u8], mode: u32) -> Result<(), StateError> {
    assert_safe_lstat(path)?;
    let temporary = temporary_for(path)?;
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .custom_flags(OFlags::NOFOLLOW.bits() as i32)
        .open(&temporary)?;
    // The umask masks the mode of `open`; the watchdog reads some of these files.
    let written = file
        .set_permissions(fs::Permissions::from_mode(mode))
        .and_then(|()| file.write_all(data))
        .and_then(|()| file.sync_all());
    drop(file);
    if let Err(error) = written {
        let _ = fs::remove_file(&temporary);
        return Err(error.into());
    }
    fs::rename(&temporary, path)?;
    fsync_directory(parent_of(path))?;
    Ok(())
}

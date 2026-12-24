//! Upload files on disk: `<root>/<apartment>/...`. Written to a temporary
//! file and renamed, so a half-written blob is never visible.

use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};

use crate::crypto;
use crate::settings::Env;

#[derive(Debug, Clone)]
pub struct BlobRoot(pub PathBuf);

/// An upload in progress; dropping it removes the temporary file.
pub struct PendingUpload {
    file: std::fs::File,
    temp: PathBuf,
    target: PathBuf,
    relative: String,
    done: bool,
}

/// A relative path that stays below its root.
fn below_root(relative: &str) -> io::Result<&Path> {
    let path = Path::new(relative);
    if path
        .components()
        .all(|part| matches!(part, Component::Normal(_)))
        && !relative.is_empty()
    {
        Ok(path)
    } else {
        Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "path leaves the storage directory",
        ))
    }
}

impl BlobRoot {
    /// The directory an environment variable names. Unset is accepted here
    /// and fails at the first use, as on the Python side.
    pub fn from_env(env: &Env, name: &str) -> Self {
        Self(env.non_empty(name).map(PathBuf::from).unwrap_or_default())
    }

    fn path(&self, relative: &str) -> io::Result<PathBuf> {
        if self.0.as_os_str().is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                "no storage directory is configured",
            ));
        }
        Ok(self.0.join(below_root(relative)?))
    }

    /// `directory` is relative to the root; the file gets a random name.
    pub fn begin(&self, directory: &str, suffix: &str) -> io::Result<PendingUpload> {
        let directory_path = self.path(directory)?;
        std::fs::create_dir_all(&directory_path)?;
        let id = crypto::hex(&crypto::random_bytes::<16>().map_err(io::Error::other)?);
        let name = format!("{id}.{suffix}");
        let temp = directory_path.join(format!("{name}.tmp"));
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        Ok(PendingUpload {
            file: options.open(&temp)?,
            temp,
            target: directory_path.join(&name),
            relative: format!("{directory}/{name}"),
            done: false,
        })
    }

    /// The whole file, read off the async threads.
    pub async fn read(&self, relative: &str) -> io::Result<Vec<u8>> {
        let path = self.path(relative)?;
        tokio::task::spawn_blocking(move || std::fs::read(path))
            .await
            .map_err(io::Error::other)?
    }

    /// A missing file is fine.
    pub fn delete(&self, relative: &str) -> io::Result<()> {
        match std::fs::remove_file(self.path(relative)?) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error),
            _ => Ok(()),
        }
    }
}

impl PendingUpload {
    pub fn write(&mut self, chunk: &[u8]) -> io::Result<()> {
        self.file.write_all(chunk)
    }

    pub fn temp_path(&self) -> &Path {
        &self.temp
    }

    /// Returns the path relative to the root, as the database stores it.
    pub fn finalize(mut self) -> io::Result<String> {
        self.file.flush()?;
        std::fs::rename(&self.temp, &self.target)?;
        self.done = true;
        Ok(std::mem::take(&mut self.relative))
    }
}

impl Drop for PendingUpload {
    fn drop(&mut self) {
        if !self.done {
            // Best effort: a leftover temporary file is harmless.
            let _ = std::fs::remove_file(&self.temp);
        }
    }
}

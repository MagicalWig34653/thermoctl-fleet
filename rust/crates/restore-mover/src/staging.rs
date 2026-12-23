//! The staging directory, held open: every access is `openat` relative to a descriptor that
//! was opened once, on a single name, never following a symlink. Renaming the directory or
//! "zigbee2mqtt" away during a run therefore redirects nothing.

use crate::{Error, detail, is_dir_no_symlink};
use rustix::fs::{AtFlags, Dir, FileType, Mode, OFlags, Stat};
use rustix::io::Errno;
use std::fs::File;
use std::io::Read;
use std::os::fd::{AsFd, BorrowedFd, OwnedFd};
use std::path::Path;

const ZIGBEE_DIR: &str = "zigbee2mqtt";
const MANIFEST: &str = "manifest.json";
/// The manifest is agent-controlled.
const MAX_MANIFEST_BYTES: u64 = 64 * 1024;

const DIRECTORY: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);

pub struct StagingRoot {
    root: OwnedFd,
    zigbee: Option<OwnedFd>,
}

#[cfg(test)]
type Hook = Option<Box<dyn FnMut()>>;
#[cfg(test)]
thread_local! {
    static POST_LSTAT: std::cell::RefCell<Hook> = const { std::cell::RefCell::new(None) };
}

/// Lets a test swap an entry between its lstat and its open.
#[cfg(test)]
pub fn set_post_lstat_hook(hook: Hook) {
    POST_LSTAT.set(hook);
}

fn post_lstat() {
    #[cfg(test)]
    POST_LSTAT.with_borrow_mut(|hook| {
        if let Some(hook) = hook {
            hook();
        }
    });
}

fn lstat(dir: BorrowedFd, name: &str) -> Result<Stat, Error> {
    Ok(rustix::fs::statat(dir, name, AtFlags::SYMLINK_NOFOLLOW)?)
}

fn kind(info: &Stat) -> FileType {
    FileType::from_raw_mode(info.st_mode)
}

fn require_lone_regular_file(info: &Stat) -> Result<(), Error> {
    if kind(info) != FileType::RegularFile {
        return Err(Error::NotRegular);
    }
    if info.st_nlink != 1 {
        return Err(Error::HardLinked);
    }
    Ok(())
}

/// Opens a name that was just checked, then checks the descriptor: it must still be a lone
/// regular file and the same one.
fn open_checked(dir: BorrowedFd, name: &str, seen: &Stat) -> Result<(File, u64), Error> {
    post_lstat();
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let fd = match rustix::fs::openat(dir, name, flags, Mode::empty()) {
        Err(Errno::LOOP) => return Err(Error::Unsafe(detail::UNSAFE_STAGING)),
        other => other?,
    };
    let now = rustix::fs::fstat(&fd)?;
    require_lone_regular_file(&now)?;
    if (now.st_dev, now.st_ino) != (seen.st_dev, seen.st_ino) {
        return Err(Error::Unsafe(detail::UNSAFE_STAGING));
    }
    Ok((File::from(fd), now.st_size.try_into().unwrap_or(0)))
}

fn names(dir: BorrowedFd) -> Result<Vec<Vec<u8>>, Error> {
    let mut names = Vec::new();
    for entry in Dir::read_from(dir)? {
        let name = entry?.file_name().to_bytes().to_vec();
        if name != b"." && name != b".." {
            names.push(name);
        }
    }
    Ok(names)
}

fn unlink(dir: BorrowedFd, name: &str, flags: AtFlags) -> Result<(), Error> {
    match rustix::fs::unlinkat(dir, name, flags) {
        Err(Errno::NOENT) => Ok(()),
        other => Ok(other?),
    }
}

/// Removes a single name unless it is a directory.
fn remove_leaf(dir: BorrowedFd, name: &str) -> Result<(), Error> {
    match lstat(dir, name) {
        Err(Error::NotFound) => Ok(()),
        Err(e) => Err(e),
        Ok(info) if kind(&info) == FileType::Directory => Err(Error::Io(format!(
            "{name} is unexpectedly a directory, refusing to remove it"
        ))),
        Ok(_) => unlink(dir, name, AtFlags::empty()),
    }
}

impl StagingRoot {
    /// None if there is no staging directory, hence nothing pending.
    pub fn open(dir: &Path) -> Result<Option<Self>, Error> {
        if !is_dir_no_symlink(dir)? {
            return match std::fs::symlink_metadata(dir) {
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
                _ => Err(Error::Unsafe(detail::UNSAFE_STAGING)),
            };
        }
        let root = rustix::fs::open(dir, DIRECTORY, Mode::empty())?;
        Ok(Some(StagingRoot { root, zigbee: None }))
    }

    /// The held "zigbee2mqtt" directory, looked up once; None if it does not exist.
    fn zigbee(&mut self) -> Result<Option<BorrowedFd<'_>>, Error> {
        if self.zigbee.is_none() {
            let info = match lstat(self.root.as_fd(), ZIGBEE_DIR) {
                Err(Error::NotFound) => return Ok(None),
                other => other?,
            };
            if kind(&info) != FileType::Directory {
                return Err(Error::Unsafe(detail::UNSAFE_STAGING));
            }
            let fd = rustix::fs::openat(&self.root, ZIGBEE_DIR, DIRECTORY, Mode::empty())?;
            self.zigbee = Some(fd);
        }
        Ok(self.zigbee.as_ref().map(|fd| fd.as_fd()))
    }

    /// The directory and single name a manifest path stands for.
    fn resolve<'a>(&mut self, path: &'a str) -> Result<Option<(BorrowedFd<'_>, &'a str)>, Error> {
        match path.rsplit_once('/') {
            None => Ok(Some((self.root.as_fd(), path))),
            Some((_, name)) => Ok(self.zigbee()?.map(|dir| (dir, name))),
        }
    }

    pub fn open_entry(&mut self, path: &str) -> Result<(File, u64), Error> {
        let (dir, name) = self.resolve(path)?.ok_or(Error::NotFound)?;
        let seen = lstat(dir, name)?;
        require_lone_regular_file(&seen)?;
        open_checked(dir, name, &seen)
    }

    pub fn top_names(&self) -> Result<Vec<Vec<u8>>, Error> {
        names(self.root.as_fd())
    }

    pub fn zigbee_names(&mut self) -> Result<Option<Vec<Vec<u8>>>, Error> {
        self.zigbee()?.map(names).transpose()
    }

    pub fn remove_entry(&mut self, path: &str) -> Result<(), Error> {
        match self.resolve(path)? {
            Some((dir, name)) => remove_leaf(dir, name),
            None => Ok(()),
        }
    }

    pub fn remove_zigbee_dir(&mut self) -> Result<(), Error> {
        match lstat(self.root.as_fd(), ZIGBEE_DIR) {
            Err(Error::NotFound) => Ok(()),
            Err(e) => Err(e),
            Ok(info) if kind(&info) != FileType::Directory => Err(Error::Io(
                "zigbee2mqtt is not a real directory, refusing to remove it".into(),
            )),
            Ok(_) => unlink(self.root.as_fd(), ZIGBEE_DIR, AtFlags::REMOVEDIR),
        }
    }

    pub fn remove_manifest(&mut self) -> Result<(), Error> {
        remove_leaf(self.root.as_fd(), MANIFEST)
    }

    pub fn read_manifest_bytes(&mut self) -> Result<Option<Vec<u8>>, Error> {
        let seen = match lstat(self.root.as_fd(), MANIFEST) {
            Err(Error::NotFound) => return Ok(None),
            other => other?,
        };
        require_lone_regular_file(&seen)?;
        let (file, _) = open_checked(self.root.as_fd(), MANIFEST, &seen)?;
        let mut data = Vec::new();
        file.take(MAX_MANIFEST_BYTES + 1).read_to_end(&mut data)?;
        if data.len() as u64 > MAX_MANIFEST_BYTES {
            return Err(Error::Unsafe(detail::MANIFEST_TOO_LARGE));
        }
        Ok(Some(data))
    }
}

//! Go's lexical path functions, so that destinations are spelled exactly as in Go.

use std::ffi::OsString;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};

/// filepath.Clean.
pub fn clean(path: &[u8]) -> Vec<u8> {
    let rooted = path.first() == Some(&b'/');
    let mut kept: Vec<&[u8]> = Vec::new();
    for part in path.split(|&c| c == b'/') {
        match part {
            b"" | b"." => {}
            b".." if kept.last().is_some_and(|&p| p != b"..") => {
                kept.pop();
            }
            b".." if rooted => {}
            part => kept.push(part),
        }
    }
    let mut out = kept.join(&b'/');
    if rooted {
        out.insert(0, b'/');
    } else if out.is_empty() {
        out.push(b'.');
    }
    out
}

fn path(bytes: Vec<u8>) -> PathBuf {
    OsString::from_vec(bytes).into()
}

/// filepath.Join of a directory and a file name.
pub fn join(dir: &Path, name: &str) -> PathBuf {
    let dir = dir.as_os_str().as_bytes();
    if dir.is_empty() {
        return path(clean(name.as_bytes()));
    }
    path(clean(&[dir, b"/", name.as_bytes()].concat()))
}

/// filepath.Dir.
pub fn dir(of: &Path) -> PathBuf {
    let of = of.as_os_str().as_bytes();
    let end = of.iter().rposition(|&c| c == b'/').map_or(0, |i| i + 1);
    path(clean(&of[..end]))
}

/// The path as Go's JSON encoder sees it: one U+FFFD per invalid byte.
pub fn text(of: &Path) -> String {
    crate::manifest::utf8_like_go(of.as_os_str().as_bytes())
}

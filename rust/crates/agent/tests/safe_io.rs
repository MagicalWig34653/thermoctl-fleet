//! Port of `tests/test_agent_safe_io.py` and the writer cases of
//! `tests/test_agent_state_files_symlink.py`.

mod common;

use std::os::unix::fs::{PermissionsExt, symlink};
use std::os::unix::net::UnixListener;
use std::path::Path;
use std::process::Command;
use std::sync::mpsc;
use std::time::Duration;

use common::TempDir;
use fleet_agent::safe_io::{
    StateError, append_bytes_safe, read_bytes_safe, read_text_safe, write_bytes_safe,
};

fn fifo(path: &Path) {
    assert!(Command::new("mkfifo").arg(path).status().unwrap().success());
}

/// Fails instead of hanging if the call blocks on a FIFO.
fn quickly<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> T {
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || sender.send(work()));
    receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("blocked")
}

fn unsafe_path<T: std::fmt::Debug>(result: Result<T, StateError>) {
    assert!(matches!(result, Err(StateError::Unsafe(_))), "{result:?}");
}

#[test]
fn missing_is_none_and_a_regular_file_is_read() {
    let dir = TempDir::new();
    let path = dir.path().join("state");
    assert!(read_text_safe(&path).unwrap().is_none());
    assert!(read_bytes_safe(&path, 8).unwrap().is_none());
    std::fs::write(&path, "hello \u{e4}").unwrap();
    assert_eq!(
        read_text_safe(&path).unwrap().as_deref(),
        Some("hello \u{e4}")
    );
    std::fs::write(&path, [0xff]).unwrap();
    assert!(matches!(read_text_safe(&path), Err(StateError::NotText(_))));
}

#[test]
fn symlinks_directories_fifos_and_sockets_are_refused() {
    let dir = TempDir::new();
    let victim = dir.path().join("victim");
    std::fs::write(&victim, "secret").unwrap();
    let link = dir.path().join("link");
    symlink(&victim, &link).unwrap();
    let dangling = dir.path().join("dangling");
    symlink(dir.path().join("nothing"), &dangling).unwrap();
    let pipe = dir.path().join("pipe");
    fifo(&pipe);
    let socket = dir.path().join("socket");
    let _listener = UnixListener::bind(&socket).unwrap();

    for path in [link, dangling, dir.path().to_path_buf(), pipe, socket] {
        let copy = path.clone();
        unsafe_path(quickly(move || read_text_safe(&copy)));
        let copy = path.clone();
        unsafe_path(quickly(move || read_bytes_safe(&copy, 4)));
        let copy = path.clone();
        assert!(!quickly(move || append_bytes_safe(&copy, b"x")).unwrap());
        unsafe_path(write_bytes_safe(&path, b"x", 0o600));
    }
    assert_eq!(std::fs::read_to_string(victim).unwrap(), "secret");
    assert!(!dir.path().join("nothing").exists());
}

#[test]
fn bounded_read_and_append() {
    let dir = TempDir::new();
    let path = dir.path().join("log");
    assert!(append_bytes_safe(&path, b"one\n").unwrap());
    assert!(append_bytes_safe(&path, b"two\n").unwrap());
    assert_eq!(std::fs::read(&path).unwrap(), b"one\ntwo\n");
    assert_eq!(read_bytes_safe(&path, 3).unwrap().unwrap(), b"one\n");
}

#[test]
fn writes_are_atomic_with_the_exact_mode() {
    let dir = TempDir::new();
    let path = dir.path().join("state");
    let victim = dir.path().join("victim");
    std::fs::write(&victim, "untouched").unwrap();
    // The fixed name older versions used must not be written through.
    symlink(&victim, dir.path().join("state.tmp")).unwrap();
    for mode in [0o644, 0o600] {
        write_bytes_safe(&path, b"value", mode).unwrap();
        let found = std::fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(found & 0o777, mode);
    }
    assert_eq!(std::fs::read_to_string(victim).unwrap(), "untouched");

    // A leftover or planted temporary file is removed, never reused: the
    // process id repeats in a container.
    let temporary = dir.path().join(format!("state.tmp-{}", std::process::id()));
    std::fs::write(&temporary, "torn").unwrap();
    write_bytes_safe(&path, b"after a power cut", 0o600).unwrap();
    symlink(dir.path().join("elsewhere"), &temporary).unwrap();
    write_bytes_safe(&path, b"other", 0o600).unwrap();
    assert_eq!(std::fs::read(&path).unwrap(), b"other");
    assert!(!dir.path().join("elsewhere").exists());
    assert!(std::fs::symlink_metadata(&temporary).is_err());
}

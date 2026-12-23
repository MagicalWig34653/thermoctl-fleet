//! Runs the built binary in check mode against the recorded state and health file contracts.

mod json;

use json::{Json, fixture};
use std::path::PathBuf;
use std::process::Command;

fn temp_dir(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("wd-check-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("temp dir");
    dir
}

fn run(args: &[&str]) -> (i32, String, String) {
    let out = Command::new(env!("CARGO_BIN_EXE_thermoctl-watchdog"))
        .args(args)
        .output()
        .expect("run watchdog");
    (
        out.status.code().unwrap_or(-1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

fn check(contract: &str) {
    let dir = temp_dir(contract);
    for case in fixture(contract) {
        let (state, health) = (dir.join("state.env"), dir.join("health.env"));
        let input = case.get("input");
        for (path, content) in [
            (&state, input.get("state_file")),
            (&health, input.get("health_file")),
        ] {
            let _ = std::fs::remove_file(path);
            if let Json::Str(s) = content {
                std::fs::write(path, s).expect("write");
            }
        }
        let state = state.to_string_lossy();
        let health = health.to_string_lossy();
        let mut args = vec!["-check-mode", "-file", &state];
        if contract == "health_file" {
            args.extend(["-health-file", &health]);
        }
        let (code, stdout, stderr) = run(&args);
        let want = case.get("expected").get("check_mode");
        let name = case.get("name").str();
        assert_eq!(i64::from(code), want.get("exit_code").int(), "{name}");
        assert_eq!(stdout, want.get("stdout").str(), "{name}");
        let stderr = stderr.replace(&*dir.to_string_lossy(), "<dir>");
        assert_eq!(stderr, want.get("stderr").str(), "{name}");
    }
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn state_file_contract() {
    check("state_file");
}

#[test]
fn health_file_contract() {
    check("health_file");
}

#[test]
fn flags_follow_go() {
    assert_eq!(run(&["-check-mode"]).0, 2);
    assert_eq!(
        run(&["-check-mode"]).2,
        "thermoctl-watchdog: -file is missing\n"
    );
    assert_eq!(run(&["-nonsense"]).0, 2);
    assert_eq!(run(&["--file"]).0, 2);
    assert_eq!(run(&["-h"]).0, 0);
    let (code, _, stderr) = run(&["--check-mode=true", "--file=/nonexistent/x"]);
    assert_eq!(code, 2);
    assert_eq!(
        stderr,
        "thermoctl-watchdog: open /nonexistent/x: no such file or directory\n"
    );
}

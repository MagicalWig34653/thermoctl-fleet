//! Ports of state_test.go, health_test.go, watch_test.go and runtime_test.go, plus the
//! recorded reconcile and container runtime contracts.

#[path = "../tests/json.rs"]
mod json;

use crate::runtime::{CliRuntime, Exec};
use crate::state::{Health, State, load_state, parse_health, parse_state, read_health};
use crate::watch::{
    Clock, Outcome, Runtime, Status, at, await_health, reconcile, roll_back_to_proven,
};
use json::{Json, fixture};
use std::cell::{Cell, RefCell};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

const NOW: i64 = 1_700_000_000;

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("wd-unit-{}-{n}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("temp dir");
        TempDir(dir)
    }
    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn state(desired: &str, proven: &str, since: i64) -> State {
    State {
        desired: desired.into(),
        proven: proven.into(),
        since,
        ..State::default()
    }
}

fn parsed(input: &str) -> Result<State, String> {
    parse_state(input.as_bytes())
}

fn parsed_health(input: &str) -> Result<Health, String> {
    parse_health(input.as_bytes())
}

#[test]
fn state_complete() {
    let s = parsed("desired=sha256:9f2c\nproven=sha256:1a7b\nsince=1790000123\n").expect("parse");
    assert_eq!(s, state("sha256:9f2c", "sha256:1a7b", 1_790_000_123));
}

#[test]
fn state_without_proven_and_with_comments_and_unknown_keys() {
    let s = parsed("# comment\ndesired=sha256:9f2c\nfuture_field=something\n").expect("parse");
    assert_eq!(s, state("sha256:9f2c", "", 0));
}

#[test]
fn state_rejections() {
    for input in [
        "proven=sha256:1a7b\nsince=1790000123\n",
        "desired=d\nsomething without an equals sign\n",
        "desired=d\nsince=not-a-number\n",
        "desired=d\nesim_deadline=not-a-number\n",
    ] {
        assert!(parsed(input).is_err(), "{input}");
    }
    assert!(load_state(Path::new("/path/that/does/not/exist.env")).is_err());
}

#[test]
fn state_esim_lines() {
    let s = parsed("desired=d\nesim_previous_profile=profile-1\nesim_deadline=1790000723\n")
        .expect("parse");
    assert_eq!(s.esim_previous_profile, b"profile-1");
    assert_eq!(s.esim_deadline, 1_790_000_723);
    let s = parsed("desired=d\n").expect("parse");
    assert!(s.esim_previous_profile.is_empty() && s.esim_deadline == 0);
}

#[test]
fn line_length_limit_of_go_scanner() {
    let fits = format!("desired=d\n#{}\n", "x".repeat(65534));
    assert!(parsed(&fits).is_ok());
    let long = format!("desired=d\n#{}\n", "x".repeat(65535));
    assert_eq!(parsed(&long), Err("bufio.Scanner: token too long".into()));
    // An earlier broken line wins, as in Go.
    let both = format!("bad\n#{}\n", "x".repeat(70000));
    assert!(parsed(&both).is_err_and(|e| e.contains("without '='")));
}

#[test]
fn invalid_utf8_is_kept_byte_for_byte() {
    let s = parse_state(&b"desired= \xff \n"[..]).expect("parse");
    assert_eq!(s.desired, b"\xff");
    let e = parse_state(&b"a\x01\"\xff\n"[..]).expect_err("no equals sign");
    assert_eq!(e, "state file: line without '=': \"a\\u{1}\\\"\u{fffd}\"");
}

#[test]
fn health_parsing() {
    let dir = TempDir::new();
    let path = dir.path("health");
    std::fs::write(
        &path,
        "timestamp=1790000123\ndigest=sha256:9f2c\nversion=0.4.0\n",
    )
    .expect("write");
    let h = read_health(&path).expect("read");
    assert_eq!(h.timestamp, 1_790_000_123);
    assert_eq!(h.digest, b"sha256:9f2c");
    assert_eq!(h.version, b"0.4.0");
    assert!(read_health(&dir.path("missing")).is_err());
    for input in [
        "timestamp=not-a-timestamp\n",
        "digest=sha256:9f2c\n",
        "timestamp=1\nsomething without an equals sign\n",
    ] {
        assert!(parsed_health(input).is_err(), "{input}");
    }
    let h = parsed_health("timestamp=1790000123\nfuture_field=x\n").expect("parse");
    assert_eq!(h.timestamp, 1_790_000_123);
}

#[derive(Default)]
struct Fake {
    running: bool,
    digest: String,
    restarts: i64,
    status_error: bool,
    failing: Vec<&'static str>,
    started: Vec<String>,
    after_start: Option<Box<dyn FnMut()>>,
}

impl Runtime for Fake {
    fn start(&mut self, digest: &[u8]) -> Result<(), String> {
        let digest = String::from_utf8_lossy(digest).into_owned();
        self.started.push(digest.clone());
        if self.failing.contains(&digest.as_str()) {
            return Err("no such image".into());
        }
        if let Some(mut hook) = self.after_start.take() {
            hook();
        }
        Ok(())
    }
    fn status(&mut self) -> Result<Status, String> {
        if self.status_error {
            return Err("runtime unreachable".into());
        }
        Ok(Status {
            running: self.running,
            digest: self.digest.clone().into_bytes(),
            restarts: self.restarts,
        })
    }
}

struct FakeClock {
    t: i64,
    sleeps: usize,
}
impl FakeClock {
    fn new(t: i64) -> Self {
        FakeClock { t, sleeps: 0 }
    }
}
impl Clock for FakeClock {
    fn now(&mut self) -> i128 {
        at(self.t)
    }
    fn sleep(&mut self, d: Duration) {
        self.t += d.as_secs() as i64;
        self.sleeps += 1;
    }
}

const FULL_WINDOW: usize = 120;

fn health_file(dir: &TempDir, digest: &str, timestamp: i64) -> PathBuf {
    let path = dir.path("health.env");
    let content = format!("timestamp={timestamp}\ndigest={digest}\nversion=0.4.0\n");
    std::fs::write(&path, content).expect("write");
    path
}

/// (healthy, number of sleeps) for a swap to "sha256:new".
fn await_new(rt: &mut Fake, path: &Path, since: i64, now: i64) -> (bool, usize) {
    let mut clock = FakeClock::new(now);
    let s = state("sha256:new", "", since);
    let reason = await_health(rt, path, &s, &mut clock).expect("no runtime error");
    (reason.is_none(), clock.sleeps)
}

#[test]
fn await_health_cases() {
    let dir = TempDir::new();
    let missing = dir.path("never-written.env");
    // (digest, timestamp) or none, restarts, since, now, healthy, sleeps
    type Case = (
        Option<(&'static str, i64)>,
        i64,
        i64,
        i64,
        bool,
        Option<usize>,
    );
    let cases: [Case; 12] = [
        (Some(("sha256:new", NOW)), 0, NOW, NOW, true, Some(0)),
        (None, 0, NOW, NOW, false, Some(FULL_WINDOW)),
        (Some(("sha256:old", NOW + 999)), 0, NOW, NOW, false, None),
        (Some(("sha256:new", NOW - 1)), 0, NOW, NOW, false, None),
        (None, 3, NOW, NOW, false, Some(0)),
        (None, 0, NOW - 660, NOW, false, Some(0)),
        (None, 0, NOW - 540, NOW, false, Some(12)),
        (Some(("sha256:new", NOW)), 3, NOW, NOW, false, Some(0)),
        (
            Some(("sha256:new", NOW - 300)),
            0,
            NOW - 300,
            NOW,
            false,
            None,
        ),
        (
            Some(("sha256:new", NOW + 1800)),
            0,
            NOW,
            NOW + 1800,
            true,
            Some(0),
        ),
        (
            Some(("sha256:new", NOW)),
            0,
            NOW,
            NOW + 1800,
            false,
            Some(0),
        ),
        (None, 3, NOW, NOW + 1800, false, Some(0)),
    ];
    for (i, (content, restarts, since, now, healthy, sleeps)) in cases.into_iter().enumerate() {
        let path = match content {
            Some((digest, t)) => health_file(&dir, digest, t),
            None => missing.clone(),
        };
        let mut rt = Fake {
            restarts,
            ..Fake::default()
        };
        let got = await_new(&mut rt, &path, since, now);
        assert_eq!(got.0, healthy, "case {i}");
        if let Some(sleeps) = sleeps {
            assert_eq!(got.1, sleeps, "case {i}");
        }
    }
}

#[test]
fn await_health_propagates_runtime_error() {
    let mut rt = Fake {
        status_error: true,
        ..Fake::default()
    };
    let s = state("sha256:new", "", NOW);
    let got = await_health(
        &mut rt,
        Path::new("/nonexistent"),
        &s,
        &mut FakeClock::new(NOW),
    );
    assert!(got.is_err());
}

#[test]
fn extreme_timestamps_do_not_panic() {
    let dir = TempDir::new();
    for since in [i64::MIN, -1, 0, i64::MAX] {
        for t in [i64::MIN, i64::MAX] {
            let path = health_file(&dir, "sha256:new", t);
            await_new(&mut Fake::default(), &path, since, NOW);
        }
    }
}

#[test]
fn roll_back() {
    let mut log = Vec::new();
    let mut rt = Fake::default();
    assert!(roll_back_to_proven(&mut rt, &state("d", "", 0), "test", &mut log).is_err());
    assert!(rt.started.is_empty());
    roll_back_to_proven(&mut rt, &state("d", "p", 0), "why", &mut log).expect("start");
    assert_eq!(rt.started, ["p"]);
    assert_eq!(log, b"thermoctl-watchdog: rolled back to p: why\n");
    rt.failing = vec!["p"];
    assert!(roll_back_to_proven(&mut rt, &state("d", "p", 0), "why", &mut log).is_err());
}

fn pass(rt: &mut Fake, s: &State, path: &Path) -> (Outcome, bool, usize) {
    let mut clock = FakeClock::new(NOW);
    let (outcome, result) = reconcile(rt, s, path, &mut clock, &mut Vec::new());
    (outcome, result.is_ok(), clock.sleeps)
}

#[test]
fn reconcile_cases() {
    let dir = TempDir::new();
    let missing = dir.path("missing.env");
    let fake = |running: bool, digest: &str| Fake {
        running,
        digest: digest.into(),
        ..Fake::default()
    };
    let swap = state("sha256:new", "sha256:old", NOW);
    let same = state("sha256:same", "sha256:same", 0);

    let mut rt = Fake {
        status_error: true,
        ..Fake::default()
    };
    assert_eq!(pass(&mut rt, &swap, &missing), (Outcome::Ok, false, 0));

    let mut rt = fake(true, "sha256:unrelated");
    assert_eq!(pass(&mut rt, &swap, &missing), (Outcome::Ok, true, 0));
    assert!(rt.started.is_empty());

    let mut rt = Fake::default();
    assert_eq!(pass(&mut rt, &same, &missing), (Outcome::Ok, true, 0));
    assert_eq!(rt.started, ["sha256:same"]);

    let mut rt = Fake {
        failing: vec!["sha256:same"],
        ..Fake::default()
    };
    assert_eq!(pass(&mut rt, &same, &missing), (Outcome::Ok, false, 0));
    assert_eq!(rt.started.len(), 1);

    let path = dir.path("health.env");
    let written = path.clone();
    let mut rt = Fake {
        after_start: Some(Box::new(move || {
            let content = format!("timestamp={NOW}\ndigest=sha256:new\nversion=0.5.0\n");
            std::fs::write(&written, content).expect("write");
        })),
        ..Fake::default()
    };
    assert_eq!(pass(&mut rt, &swap, &path), (Outcome::Ok, true, 0));
    assert_eq!(rt.started, ["sha256:new"]);

    let mut rt = Fake::default();
    let got = pass(&mut rt, &swap, &missing);
    assert_eq!(got, (Outcome::RolledBack, true, FULL_WINDOW));
    assert_eq!(rt.started, ["sha256:new", "sha256:old"]);

    let mut rt = Fake {
        restarts: 3,
        ..Fake::default()
    };
    assert_eq!(
        pass(&mut rt, &swap, &missing),
        (Outcome::RolledBack, true, 0)
    );

    // A failed rollback still reports "rolled back" (ported unchanged).
    let mut rt = Fake::default();
    let got = pass(&mut rt, &state("sha256:new", "", NOW), &missing);
    assert_eq!(got, (Outcome::RolledBack, false, FULL_WINDOW));
    assert_eq!(rt.started, ["sha256:new"]);

    let mut rt = fake(true, "sha256:new");
    let old = state("sha256:new", "sha256:old", NOW - 660);
    assert_eq!(
        pass(&mut rt, &old, &missing),
        (Outcome::RolledBack, true, 0)
    );
    assert_eq!(rt.started, ["sha256:old"]);

    let path = health_file(&dir, "sha256:new", NOW - 30);
    let mut rt = fake(true, "sha256:new");
    let resumed = state("sha256:new", "sha256:old", NOW - 540);
    assert_eq!(pass(&mut rt, &resumed, &path), (Outcome::Ok, true, 0));
    assert!(rt.started.is_empty());
}

/// The contract's scripted runtime, sharing its clock.
struct Scripted {
    now: Rc<Cell<i64>>,
    script: Json,
    calls: i64,
    started: Vec<String>,
}

impl Runtime for Scripted {
    fn start(&mut self, digest: &[u8]) -> Result<(), String> {
        let digest = String::from_utf8_lossy(digest).into_owned();
        self.started.push(digest.clone());
        match self.script.get("start_errors").get(&digest).str() {
            "" => Ok(()),
            e => Err(e.to_owned()),
        }
    }
    fn status(&mut self) -> Result<Status, String> {
        self.calls += 1;
        let error = self.script.get("status_error").str();
        let on_call = self.script.get("status_error_on_call").int();
        if !error.is_empty() && (on_call == 0 || on_call == self.calls) {
            return Err(error.to_owned());
        }
        let due = self.now.get() - NOW >= self.script.get("restarts_from_seconds").int();
        Ok(Status {
            running: self.script.get("running").flag(),
            digest: self.script.get("digest").str().into(),
            restarts: if due {
                self.script.get("restarts").int()
            } else {
                0
            },
        })
    }
}

struct ScriptClock {
    now: Rc<Cell<i64>>,
    writes: Vec<Json>,
    path: PathBuf,
    sleeps: i64,
}

impl ScriptClock {
    fn apply(&self) {
        for w in &self.writes {
            if w.get("at_seconds").int() <= self.now.get() - NOW {
                std::fs::write(&self.path, w.get("content").str()).expect("write");
            }
        }
    }
}

impl Clock for ScriptClock {
    fn now(&mut self) -> i128 {
        at(self.now.get())
    }
    fn sleep(&mut self, d: Duration) {
        self.sleeps += 1;
        assert!(self.sleeps <= 1000, "scenario never returns");
        self.now.set(self.now.get() + d.as_secs() as i64);
        self.apply();
    }
}

#[test]
fn reconcile_contract() {
    for case in fixture("reconcile") {
        let (name, input, want) = (
            case.get("name").str(),
            case.get("input"),
            case.get("expected"),
        );
        let dir = TempDir::new();
        let now = Rc::new(Cell::new(NOW));
        let mut clock = ScriptClock {
            now: now.clone(),
            writes: input.get("health_writes").list().to_vec(),
            path: dir.path("health.env"),
            sleeps: 0,
        };
        clock.apply();
        let mut rt = Scripted {
            now: now.clone(),
            script: input.get("runtime").clone(),
            calls: 0,
            started: Vec::new(),
        };
        let s = input.get("state");
        let s = state(
            s.get("desired").str(),
            s.get("proven").str(),
            s.get("since").int(),
        );
        let path = clock.path.clone();
        let mut log = Vec::new();
        let (outcome, result) = reconcile(&mut rt, &s, &path, &mut clock, &mut log);
        let outcome = match outcome {
            Outcome::Ok => "ok",
            Outcome::RolledBack => "rolled_back",
        };
        assert_eq!(outcome, want.get("outcome").str(), "{name}");
        let error = result.err().map_or(Json::Null, Json::Str);
        assert_eq!(&error, want.get("error"), "{name}");
        assert_eq!(rt.started, want.get("started").strings(), "{name}");
        assert_eq!(clock.sleeps, want.get("sleeps").int(), "{name}");
        assert_eq!(now.get() - NOW, want.get("elapsed_seconds").int(), "{name}");
        assert_eq!(rt.calls, want.get("status_calls").int(), "{name}");
        assert_eq!(
            String::from_utf8_lossy(&log),
            want.get("stderr").str(),
            "{name}"
        );
    }
}

type Argv = Rc<RefCell<Vec<Vec<String>>>>;

/// Records every command; answers "inspect" and "image inspect" with fixed output.
fn recording(
    argv: &Argv,
    container: &str,
    image: &str,
    fail: bool,
) -> CliRuntime<impl Exec + use<>> {
    let (argv, container, image) = (argv.clone(), container.to_owned(), image.to_owned());
    CliRuntime {
        bin: "docker".into(),
        compose: "/etc/thermoctl-agent/compose.yml".into(),
        repo: "registry.example/agent".into(),
        exec: move |bin: &str, args: &[&str], _capture: bool| {
            let mut line = vec![bin.to_owned()];
            line.extend(args.iter().map(|a| (*a).to_owned()));
            argv.borrow_mut().push(line);
            if fail {
                return Err("exit status 1".to_owned());
            }
            let out = if args.first() == Some(&"image") {
                &image
            } else {
                &container
            };
            Ok(out.clone().into_bytes())
        },
    }
}

#[test]
fn container_runtime_contract() {
    for case in fixture("container_runtime") {
        let (name, input, want) = (
            case.get("name").str(),
            case.get("input"),
            case.get("expected"),
        );
        let argv = Argv::default();
        let mut rt = recording(
            &argv,
            input.get("inspect_output").str(),
            input.get("repo_digests_output").str(),
            input.get("inspect_fails").flag(),
        );
        if let Json::Str(digest) = input.get("digest") {
            let error = rt
                .start(digest.as_bytes())
                .err()
                .map_or(Json::Null, Json::Str);
            assert_eq!(&error, want.get("error"), "{name}");
        } else {
            let status = rt.status().expect("status never fails");
            assert_eq!(status.running, want.get("running").flag(), "{name}");
            assert_eq!(status.digest, want.get("digest").str().as_bytes(), "{name}");
            assert_eq!(status.restarts, want.get("restarts").int(), "{name}");
        }
        let got: Vec<Vec<String>> = argv.borrow().clone();
        let expected: Vec<Vec<String>> =
            want.get("argv").list().iter().map(Json::strings).collect();
        assert_eq!(got, expected, "{name}");
    }
}

#[test]
fn restart_count_out_of_range_saturates_like_atoi() {
    for (count, want) in [
        ("99999999999999999999", i64::MAX),
        ("-99999999999999999999", i64::MIN),
        ("x", 0),
        ("+4", 4),
    ] {
        let argv = Argv::default();
        let mut rt = recording(&argv, &format!("true {count} sha256:i"), "", false);
        assert_eq!(rt.status().expect("status").restarts, want, "{count}");
    }
}

#[test]
fn process_errors_read_like_go() {
    fn run(bin: &str, args: &[&str]) -> Result<Vec<u8>, String> {
        crate::runtime::exec(bin, args, false)
    }
    assert_eq!(run("false", &[]), Err("exit status 1".into()));
    assert_eq!(
        run("thermoctl-no-such-program", &[]),
        Err("exec thermoctl-no-such-program: no such file or directory".into())
    );
    assert!(run("sh", &["-c", "kill -9 $$"]).is_err_and(|e| e.starts_with("signal: 9")));
    assert_eq!(
        crate::runtime::exec("echo", &["hi"], true),
        Ok(b"hi\n".to_vec())
    );
    // Output of a command that is only run is discarded, never passed on.
    assert_eq!(run("echo", &["hi"]), Ok(Vec::new()));
}

#[test]
fn start_refuses_anything_not_a_plain_digest() {
    let argv = Argv::default();
    let mut rt = recording(&argv, "", "", false);
    for bad in [
        "latest".to_owned(),
        "-rm".to_owned(),
        format!("sha256:{}", "a".repeat(63)),
        format!("sha256:{}", "a".repeat(65)),
        format!("sha256:{}", "g".repeat(64)),
        format!("registry.example/agent@sha256:{}", "a".repeat(64)),
    ] {
        assert!(rt.start(bad.as_bytes()).is_err(), "{bad}");
    }
    assert!(argv.borrow().is_empty());
}

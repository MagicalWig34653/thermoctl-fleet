//! Ports of decide_test.go, inputs_test.go, loop_test.go and ledsysfs_test.go, plus the
//! three recorded LED contracts.

#[path = "../../watchdog/tests/json.rs"]
mod json;

use crate::decide::{Inputs, decide_device, decide_system};
use crate::inputs::{
    AgentStatus, HealthReport, RegistrationStatus, WatchdogState, load_agent_status, load_health,
    load_registration, load_state,
};
use crate::sysfs::{Pattern, apply_pattern, led_present};
use crate::{Flags, apply_once, check_mode, led_present_either, parse_duration, parse_flags};
use json::{Json, fixture};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

const NOW: i64 = 2_000_000_000;
const STALE: i64 = 360 * 1_000_000_000;

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("leds-{}-{n}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("temp dir");
        TempDir(dir)
    }
    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
    fn write(&self, name: &str, content: &str) -> PathBuf {
        let path = self.path(name);
        std::fs::write(&path, content).expect("write");
        path
    }
    fn fake_led() -> Self {
        let dir = TempDir::new();
        for name in ["brightness", "trigger", "delay_on", "delay_off"] {
            dir.write(name, "0\n");
        }
        dir
    }
    fn read(&self, name: &str) -> String {
        std::fs::read_to_string(self.path(name)).expect("read")
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn healthy() -> Inputs {
    Inputs {
        now: crate::decide::at(NOW),
        stale_after: STALE,
        state: Some(WatchdogState {
            desired: "sha256:a".into(),
            since: NOW - 3600,
        }),
        health: Some(HealthReport {
            timestamp: NOW - 10,
            digest: "sha256:a".into(),
        }),
        registration: None,
        agent_status: Some(AgentStatus {
            timestamp: NOW - 10,
            cloud_contact: "ok".into(),
            fault: "none".into(),
            control: "ok".into(),
        }),
    }
}

fn changed(change: impl FnOnce(&mut Inputs)) -> Inputs {
    let mut inputs = healthy();
    change(&mut inputs);
    inputs
}

fn registration(status: &str) -> Option<RegistrationStatus> {
    Some(RegistrationStatus {
        status: status.into(),
    })
}

fn agent(i: &mut Inputs) -> &mut AgentStatus {
    i.agent_status.as_mut().expect("agent status")
}

#[test]
fn decide_device_every_state() {
    use Pattern::{FastBlink, SlowBlink, SteadyOn, TwoShortBlinks};
    let nothing = changed(|i| {
        (i.state, i.health, i.agent_status) = (None, None, None);
    });
    let cases = [
        (healthy(), SteadyOn),
        (nothing, SlowBlink),
        (
            changed(|i| i.registration = registration("waiting_for_assignment")),
            FastBlink,
        ),
        (
            changed(|i| i.registration = registration("assigned")),
            SteadyOn,
        ),
        (
            changed(|i| i.health.as_mut().expect("health").digest = "sha256:other".into()),
            SlowBlink,
        ),
        (
            changed(|i| i.health.as_mut().expect("health").timestamp = NOW - 3601),
            SlowBlink,
        ),
        (
            changed(|i| i.health.as_mut().expect("health").timestamp = NOW - 361),
            SlowBlink,
        ),
        (changed(|i| i.agent_status = None), SlowBlink),
        (changed(|i| agent(i).timestamp = NOW - 3600), SlowBlink),
        (
            changed(|i| agent(i).cloud_contact = "lost".into()),
            TwoShortBlinks,
        ),
    ];
    for (n, (inputs, want)) in cases.iter().enumerate() {
        assert_eq!(decide_device(inputs), *want, "case {n}");
    }
}

#[test]
fn decide_system_every_state() {
    use Pattern::{Off, SlowBlink, SteadyOn};
    let cases = [
        (healthy(), Off),
        (changed(|i| agent(i).fault = "open".into()), SlowBlink),
        (changed(|i| agent(i).control = "stalled".into()), SteadyOn),
        (
            changed(|i| {
                agent(i).control = "stalled".into();
                agent(i).fault = "open".into();
            }),
            SteadyOn,
        ),
        (changed(|i| i.agent_status = None), SlowBlink),
        (changed(|i| agent(i).timestamp = NOW - 3600), SlowBlink),
        (
            changed(|i| i.registration = registration("waiting_for_assignment")),
            Off,
        ),
    ];
    for (n, (inputs, want)) in cases.iter().enumerate() {
        assert_eq!(decide_system(inputs), *want, "case {n}");
    }
}

#[test]
fn inputs_parse_and_missing_files() {
    let dir = TempDir::new();
    let p = dir.write(
        "state",
        "desired=sha256:aaaa\nproven=sha256:bbbb\nsince=1790000000\n",
    );
    let state = load_state(&p).expect("load").expect("present");
    assert_eq!(
        (state.desired, state.since),
        (b"sha256:aaaa".to_vec(), 1_790_000_000)
    );
    let p = dir.write(
        "health",
        "timestamp=1790000100\ndigest=sha256:cccc\nversion=0.4.0\n",
    );
    let health = load_health(&p).expect("load").expect("present");
    assert_eq!(
        (health.timestamp, health.digest),
        (1_790_000_100, b"sha256:cccc".to_vec())
    );
    let p = dir.write(
        "reg",
        "status=waiting_for_assignment\nverification_code=1234\n",
    );
    let reg = load_registration(&p).expect("load").expect("present");
    assert_eq!(reg.status, b"waiting_for_assignment");
    let p = dir.write(
        "agent",
        "timestamp=1790000200\ncloud_contact=lost\nfault=open\ncontrol=stalled\nfuture=x\n",
    );
    let a = load_agent_status(&p).expect("load").expect("present");
    assert_eq!(a.timestamp, 1_790_000_200);
    assert_eq!(
        (a.cloud_contact, a.fault, a.control),
        (b"lost".to_vec(), b"open".to_vec(), b"stalled".to_vec())
    );
    let missing = dir.path("does-not-exist");
    assert!(load_state(&missing).expect("no error").is_none());
    assert!(load_agent_status(&missing).expect("no error").is_none());
    assert!(load_state(Path::new("")).expect("no error").is_none());
    assert!(load_agent_status(&dir.write("a", "cloud_contact=ok\n")).is_err());
    assert!(load_agent_status(&dir.write("b", "not a key value line\n")).is_err());
    assert!(load_health(&dir.0).is_err_and(|e| e.ends_with("is a directory")));
}

fn flags(dir: &TempDir, device: &Path, system: &Path) -> Flags {
    Flags {
        state_file: dir.path("state.env"),
        health_file: dir.path("health.env"),
        registration_file: dir.path("registration"),
        agent_status_file: dir.path("agent.env"),
        led_device: device.to_owned(),
        led_system: system.to_owned(),
        stale_after: STALE,
        check_mode: false,
    }
}

#[test]
fn apply_once_without_led_driver_creates_nothing() {
    let dir = TempDir::new();
    let (device, system) = (dir.path("d/brightness"), dir.path("s/brightness"));
    apply_once(&flags(&dir, &device, &system), || crate::decide::at(NOW));
    assert!(!device.exists() && !system.exists());
}

#[test]
fn apply_once_writes_both_leds() {
    let dir = TempDir::new();
    dir.write("state.env", "desired=sha256:aaaa\nsince=1000000000\n");
    dir.write(
        "health.env",
        "timestamp=1999999990\ndigest=sha256:aaaa\nversion=0.4.0\n",
    );
    dir.write(
        "agent.env",
        "timestamp=1999999990\ncloud_contact=ok\nfault=open\ncontrol=ok\n",
    );
    let (device, system) = (TempDir::fake_led(), TempDir::fake_led());
    let f = flags(&dir, &device.path("brightness"), &system.path("brightness"));
    apply_once(&f, || {
        // The clock is read after every input file.
        dir.write("health.env", "broken");
        crate::decide::at(NOW)
    });
    assert_eq!(device.read("trigger"), "none\n");
    assert_eq!(device.read("brightness"), "1\n");
    assert_eq!(system.read("trigger"), "timer\n");
}

#[test]
fn apply_once_without_inputs_is_conservative() {
    let dir = TempDir::new();
    let (device, system) = (TempDir::fake_led(), TempDir::fake_led());
    let f = flags(&dir, &device.path("brightness"), &system.path("brightness"));
    apply_once(&f, || crate::decide::at(NOW));
    assert_eq!(device.read("trigger"), "timer\n");
    assert_eq!(system.read("trigger"), "timer\n");
}

#[test]
fn check_mode_output() {
    let dir = TempDir::new();
    let p = dir.write(
        "agent",
        "timestamp=1790000200\ncloud_contact=lost\nfault=open\ncontrol=stalled\n",
    );
    let mut out = Vec::new();
    check_mode(&p, &mut out).expect("ok");
    assert_eq!(
        String::from_utf8_lossy(&out),
        "AGENT_STATUS_TIMESTAMP=1790000200\nCLOUD_CONTACT=lost\nFAULT=open\nCONTROL=stalled\n"
    );
    assert_eq!(
        check_mode(&dir.path("missing"), &mut out),
        Err("agent status file is missing".into())
    );
}

#[test]
fn led_presence() {
    let dir = TempDir::new();
    let missing = dir.path("brightness");
    let present = TempDir::fake_led();
    assert!(!led_present(&missing));
    assert!(led_present(&present.path("brightness")));
    assert!(!led_present_either(&missing, &missing));
    assert!(led_present_either(&present.path("brightness"), &missing));
    apply_pattern(&missing, Pattern::SlowBlink).expect("missing LED is not an error");
}

#[test]
fn durations_and_flags_follow_go() {
    for (text, want) in [
        ("0", Some(0)),
        ("360s", Some(STALE)),
        ("6m0s", Some(STALE)),
        ("1h30m", Some(5_400_000_000_000)),
        ("-1.5s", Some(-1_500_000_000)),
        ("+.5ms", Some(500_000)),
        ("100us", Some(100_000)),
        ("100\u{b5}s", Some(100_000)),
        ("7ns", Some(7)),
        ("", None),
        ("5", None),
        ("s", None),
        (".s", None),
        ("1d", None),
        ("9999999999h", None),
        ("-", None),
    ] {
        assert_eq!(parse_duration(text), want, "{text}");
    }
    let parse = |args: &[&str]| parse_flags(args.iter().map(|a| (*a).to_owned()));
    let f = parse(&[]).expect("defaults");
    assert_eq!(f.stale_after, STALE);
    assert_eq!(
        f.state_file,
        Path::new("/var/lib/thermoctl-watchdog/state.env")
    );
    assert_eq!(f.health_file, Path::new("/run/thermoctl-agent/health.env"));
    assert_eq!(
        f.registration_file,
        Path::new("/var/lib/thermoctl-agent/registration_status")
    );
    assert_eq!(
        f.agent_status_file,
        Path::new("/run/thermoctl-agent/led-status.env")
    );
    assert_eq!(
        f.led_device,
        Path::new("/sys/class/leds/thermoctl-device/brightness")
    );
    assert_eq!(
        f.led_system,
        Path::new("/sys/class/leds/thermoctl-system/brightness")
    );
    let f = parse(&["--stale-after=1s", "-led-device", "x", "-check-mode"]).expect("parse");
    assert!(f.check_mode && f.stale_after == 1_000_000_000 && f.led_device == Path::new("x"));
    assert!(matches!(parse(&["-stale-after", "soon"]), Err(2)));
    assert!(matches!(parse(&["-nonsense"]), Err(2)));
    assert!(matches!(parse(&["-help"]), Err(0)));
}

fn pattern_name(p: Pattern) -> &'static str {
    match p {
        Pattern::Off => "off",
        Pattern::SteadyOn => "steady-on",
        Pattern::SlowBlink => "slow-blink",
        Pattern::FastBlink => "fast-blink",
        Pattern::TwoShortBlinks => "two-short-blinks",
    }
}

#[test]
fn decide_contract() {
    for case in fixture("leds_decide") {
        let input = case.get("input");
        let some = |key: &str| Some(input.get(key)).filter(|v| **v != Json::Null);
        let text = |v: &Json, key: &str| v.get(key).str().as_bytes().to_vec();
        let inputs = Inputs {
            now: crate::decide::at(input.get("now_unix").int()),
            stale_after: input.get("stale_after_seconds").int() * 1_000_000_000,
            state: some("state").map(|v| WatchdogState {
                desired: text(v, "desired"),
                since: v.get("since").int(),
            }),
            health: some("health").map(|v| HealthReport {
                timestamp: v.get("timestamp").int(),
                digest: text(v, "digest"),
            }),
            registration: some("registration").map(|v| RegistrationStatus {
                status: text(v, "status"),
            }),
            agent_status: some("agent_status").map(|v| AgentStatus {
                timestamp: v.get("timestamp").int(),
                cloud_contact: text(v, "cloud_contact"),
                fault: text(v, "fault"),
                control: text(v, "control"),
            }),
        };
        let name = case.get("name").str();
        let want = case.get("expected");
        if name.starts_with("device/") {
            assert_eq!(
                pattern_name(decide_device(&inputs)),
                want.get("device").str(),
                "{name}"
            );
        } else {
            assert_eq!(
                pattern_name(decide_system(&inputs)),
                want.get("system").str(),
                "{name}"
            );
        }
    }
}

#[test]
fn input_files_contract() {
    for case in fixture("leds_input_files") {
        let (name, input, want) = (
            case.get("name").str(),
            case.get("input"),
            case.get("expected"),
        );
        let dir = TempDir::new();
        let path = dir.path("input.env");
        if let Json::Str(content) = input.get("content") {
            dir.write("input.env", content);
        }
        let text = |v: &[u8]| Json::Str(String::from_utf8_lossy(v).into_owned());
        let map = |fields: Vec<(&str, Json)>| {
            Json::Map(fields.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
        };
        let result = match input.get("kind").str() {
            "state" => load_state(&path).map(|v| {
                v.map(|v| {
                    map(vec![
                        ("desired", text(&v.desired)),
                        ("since", Json::Int(v.since)),
                    ])
                })
            }),
            "health" => load_health(&path).map(|v| {
                v.map(|v| {
                    map(vec![
                        ("digest", text(&v.digest)),
                        ("timestamp", Json::Int(v.timestamp)),
                    ])
                })
            }),
            "registration" => {
                load_registration(&path).map(|v| v.map(|v| map(vec![("status", text(&v.status))])))
            }
            _ => load_agent_status(&path).map(|v| {
                v.map(|v| {
                    map(vec![
                        ("cloud_contact", text(&v.cloud_contact)),
                        ("control", text(&v.control)),
                        ("fault", text(&v.fault)),
                        ("timestamp", Json::Int(v.timestamp)),
                    ])
                })
            }),
        };
        let (value, error) = match result {
            Ok(value) => (value.unwrap_or(Json::Null), Json::Null),
            Err(e) => (Json::Null, Json::Str(e)),
        };
        assert_eq!(&value, want.get("value"), "{name}");
        assert_eq!(&error, want.get("error"), "{name}");
    }
}

/// The two "unknown pattern" cases cannot be expressed: `Pattern` is a closed enum.
#[test]
fn sysfs_contract() {
    let mut skipped = 0;
    for case in fixture("leds_sysfs") {
        let (name, input, want) = (
            case.get("name").str(),
            case.get("input"),
            case.get("expected"),
        );
        let pattern = match input.get("pattern").str() {
            "off" => Pattern::Off,
            "steady-on" => Pattern::SteadyOn,
            "slow-blink" => Pattern::SlowBlink,
            "fast-blink" => Pattern::FastBlink,
            "two-short-blinks" => Pattern::TwoShortBlinks,
            _ => {
                skipped += 1;
                continue;
            }
        };
        let dir = TempDir::new();
        if input.get("led_present").flag() {
            dir.write("brightness", "");
        }
        apply_pattern(&dir.path("brightness"), pattern).expect("apply");
        let mut files: Vec<(String, Json)> = std::fs::read_dir(&dir.0)
            .expect("list")
            .map(|e| {
                let name = e.expect("entry").file_name().to_string_lossy().into_owned();
                let content = Json::Str(dir.read(&name));
                (name, content)
            })
            .collect();
        files.sort_by(|a, b| a.0.cmp(&b.0));
        assert_eq!(&Json::Map(files), want.get("files"), "{name}");
    }
    assert_eq!(skipped, 2);
}

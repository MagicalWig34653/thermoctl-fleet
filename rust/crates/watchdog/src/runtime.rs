//! The container runtime, addressed only through its command-line tool.
//!
//! `start` never runs a digest directly: it tags `<repo>@<digest>` (local, no network) under
//! the name the fixed compose file of the image references, then re-applies that file with
//! `--pull never`. Restart policy and volumes live in that file.

use crate::watch::{Runtime, Status};
use crate::{go_error, quote};
use std::num::IntErrorKind;
use std::process::{Command, Stdio};

const AGENT_CONTAINER: &str = "thermoctl-agent";

/// (program, arguments, whether stdout is wanted) -> stdout.
pub trait Exec: FnMut(&str, &[&str], bool) -> Result<Vec<u8>, String> {}
impl<T: FnMut(&str, &[&str], bool) -> Result<Vec<u8>, String>> Exec for T {}

pub struct CliRuntime<X> {
    pub bin: String,
    pub compose: String,
    pub repo: String,
    pub exec: X,
}

pub fn exec(bin: &str, args: &[&str], capture: bool) -> Result<Vec<u8>, String> {
    let stdout = if capture {
        Stdio::piped()
    } else {
        Stdio::null()
    };
    let child = Command::new(bin)
        .args(args)
        .stdin(Stdio::null())
        .stdout(stdout)
        .stderr(Stdio::null())
        .spawn();
    let output = child.and_then(|c| c.wait_with_output());
    let output = output.map_err(|e| format!("exec {bin}: {}", go_error(&e)))?;
    match output.status.code() {
        Some(0) => Ok(output.stdout),
        Some(code) => Err(format!("exit status {code}")),
        None => Err(output.status.to_string()),
    }
}

/// The only shape a digest may have before it reaches the argument list.
fn is_digest(digest: &str) -> bool {
    digest.strip_prefix("sha256:").is_some_and(|hex| {
        hex.len() == 64 && hex.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
    })
}

/// Go's strconv.Atoi with the error ignored.
fn atoi(text: &str) -> i64 {
    text.parse()
        .unwrap_or_else(|e: std::num::ParseIntError| match e.kind() {
            IntErrorKind::PosOverflow => i64::MAX,
            IntErrorKind::NegOverflow => i64::MIN,
            _ => 0,
        })
}

impl<X: Exec> CliRuntime<X> {
    /// The manifest digest of a local image for `repo`; empty if there is none.
    fn repo_digest(&mut self, image: &str) -> Vec<u8> {
        let format = "{{range .RepoDigests}}{{.}} {{end}}";
        let args = ["image", "inspect", "-f", format, image];
        let Ok(out) = (self.exec)(&self.bin, &args, true) else {
            return Vec::new();
        };
        let prefix = format!("{}@", self.repo);
        let out = String::from_utf8_lossy(&out);
        let mut entries = out.split_whitespace();
        let found = entries.find_map(|e| e.strip_prefix(&prefix));
        found.unwrap_or_default().into()
    }
}

impl<X: Exec> Runtime for CliRuntime<X> {
    fn start(&mut self, digest: &[u8]) -> Result<(), String> {
        let text = std::str::from_utf8(digest).ok().filter(|d| is_digest(d));
        let Some(text) = text else {
            let digest = quote(digest);
            return Err(format!(
                "refusing to start {digest}: not a plain sha256 digest"
            ));
        };
        let image = format!("{}@{text}", self.repo);
        let target = format!("{AGENT_CONTAINER}:current");
        (self.exec)(&self.bin, &["tag", &image, &target], false)
            .map_err(|e| format!("tagging {}: {e}", quote(image.as_bytes())))?;
        #[rustfmt::skip]
        let up = ["compose", "-f", &self.compose, "up", "-d", "--pull", "never", "--force-recreate", "agent"];
        (self.exec)(&self.bin, &up, false).map(drop)
    }

    /// A container that does not exist yet is "not running", not an error.
    fn status(&mut self) -> Result<Status, String> {
        let format = "{{.State.Running}} {{.RestartCount}} {{.Image}}";
        let args = ["inspect", "-f", format, AGENT_CONTAINER];
        let out = (self.exec)(&self.bin, &args, true).unwrap_or_default();
        let out = String::from_utf8_lossy(&out);
        let fields: Vec<&str> = out.split_whitespace().collect();
        let [running, restarts, image, ..] = fields[..] else {
            return Ok(Status::stopped());
        };
        if running != "true" {
            return Ok(Status::stopped());
        }
        Ok(Status {
            running: true,
            digest: self.repo_digest(image),
            restarts: atoi(restarts),
        })
    }
}

impl Status {
    fn stopped() -> Status {
        Status {
            running: false,
            digest: Vec::new(),
            restarts: 0,
        }
    }
}

//! The few calls of the Docker Engine API the agent makes, over the local Unix
//! socket: no SDK, no command line, no registry contact of its own.

use std::fmt;
use std::path::Path;
use std::time::Duration;

use serde_json::{Map, Value, json};

use crate::http::{Client, Request, Response};
use crate::pytext;

pub const DEFAULT_DOCKER_SOCKET: &str = "/var/run/docker.sock";
/// The container a swap replaces is renamed, not removed, until the new one is
/// healthy. `image/common/thermoctl/thermoctl-start.sh` uses the same suffix.
const PREVIOUS_SUFFIX: &str = "-previous";
/// A container whose image defines no health check must have been up this long.
pub const STEADY_WITHOUT_HEALTHCHECK_S: i64 = 60;
const TIMEOUT: Duration = Duration::from_secs(30);
const RECREATE_TIMEOUT: Duration = Duration::from_secs(120);
const PULL_TIMEOUT: Duration = Duration::from_secs(600);

#[derive(Debug)]
pub struct DockerError(pub String);

impl fmt::Display for DockerError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for DockerError {}

fn failed(error: impl fmt::Display) -> DockerError {
    DockerError(error.to_string())
}

/// Splits the multiplexed log stream (8-byte header per frame) into lines. A
/// truncated last frame ends the reading.
pub fn demultiplex(raw: &[u8]) -> Vec<String> {
    let mut text = Vec::new();
    let mut rest = raw;
    while let Some((header, body)) = rest.split_first_chunk::<8>() {
        let [_, _, _, _, a, b, c, d] = *header;
        let length = u32::from_be_bytes([a, b, c, d]) as usize;
        let Some((payload, after)) = body.split_at_checked(length) else {
            break;
        };
        text.extend_from_slice(payload);
        rest = after;
    }
    pytext::splitlines(&String::from_utf8_lossy(&text))
        .into_iter()
        .map(str::to_owned)
        .collect()
}

fn encode(value: &str) -> String {
    value
        .bytes()
        .map(|b| {
            if b.is_ascii_alphanumeric() || b"-._~".contains(&b) {
                char::from(b).to_string()
            } else {
                format!("%{b:02X}")
            }
        })
        .collect()
}

fn success(response: &Response, also: &[u16]) -> Result<(), DockerError> {
    if (200..300).contains(&response.status) || also.contains(&response.status) {
        Ok(())
    } else {
        Err(DockerError(format!(
            "the container engine answered {}",
            response.status
        )))
    }
}

fn running(state: &Map<String, Value>) -> bool {
    state.get("Running").and_then(Value::as_bool) == Some(true)
        && state.get("Restarting").and_then(Value::as_bool) != Some(true)
}

pub struct Docker {
    client: Client,
}

impl Docker {
    pub fn new(socket: &Path) -> Result<Self, DockerError> {
        let client = Client::local("http://docker", Some(socket)).map_err(failed)?;
        Ok(Self { client })
    }

    fn send(&self, request: Request, also: &[u16]) -> Result<Response, DockerError> {
        let response = self.client.send(request).map_err(failed)?;
        success(&response, also)?;
        Ok(response)
    }

    fn get_json(&self, target: &str) -> Result<Value, DockerError> {
        let response = self.send(Request::get(target).timeout(TIMEOUT), &[])?;
        serde_json::from_slice(&response.body).map_err(failed)
    }

    /// The last `n` lines of a container's log.
    pub fn log_lines(&self, container: &str, n: u16) -> Result<Vec<String>, DockerError> {
        let target = format!("/containers/{container}/logs?stdout=1&stderr=1&tail={n}");
        let response = self.send(Request::get(&target).timeout(TIMEOUT), &[])?;
        Ok(demultiplex(&response.body))
    }

    /// The lines since `since` (Unix seconds), bounded in bytes and lines. The
    /// flag says that a bound, not the window, cut some off.
    pub fn log_window(
        &self,
        container: &str,
        since: i64,
        max_lines: usize,
        max_bytes: usize,
    ) -> Result<(Vec<String>, bool), DockerError> {
        let target = format!("/containers/{container}/logs?stdout=1&stderr=1&since={since}");
        let mut stream = self
            .client
            .open_stream(Request::get(&target).timeout(TIMEOUT), TIMEOUT)
            .map_err(failed)?;
        if !(200..300).contains(&stream.status) {
            return Err(DockerError(format!(
                "the container engine answered {}",
                stream.status
            )));
        }
        let mut raw = Vec::new();
        let mut truncated = false;
        while let Some(chunk) = stream.next_chunk().map_err(failed)? {
            let room = max_bytes - raw.len();
            if room == 0 || chunk.len() > room {
                raw.extend_from_slice(&chunk[..room.min(chunk.len())]);
                truncated = true;
                break;
            }
            raw.extend_from_slice(&chunk);
        }
        let mut lines = demultiplex(&raw);
        if lines.len() > max_lines {
            lines.drain(..lines.len() - max_lines);
            truncated = true;
        }
        Ok((lines, truncated))
    }

    pub fn inspect(&self, container: &str) -> Result<Value, DockerError> {
        self.get_json(&format!("/containers/{container}/json"))
    }

    /// The part of an inspection that goes into a diagnostic bundle.
    pub fn container_state(&self, container: &str) -> Result<Value, DockerError> {
        let found = self.inspect(container)?;
        let state = &found["State"];
        Ok(json!({
            "status": state["Status"],
            "started_at": state["StartedAt"],
            "restart_count": found["RestartCount"],
            "health": state["Health"]["Status"],
            "image": found["Image"],
        }))
    }

    /// `None`: cannot tell right now. Without a health check a single look says
    /// little, so the container counts only once it has been up for a while.
    pub fn healthy(&self, container: &str) -> Option<bool> {
        let found = self.inspect(container).ok()?;
        let state = found.get("State")?.as_object()?;
        if let Some(health) = state.get("Health").and_then(Value::as_object) {
            return Some(health.get("Status").and_then(Value::as_str) == Some("healthy"));
        }
        let steady = state
            .get("StartedAt")
            .and_then(Value::as_str)
            .and_then(|at| at.parse::<jiff::Timestamp>().ok())
            .is_some_and(|at| {
                jiff::Timestamp::now().as_second() - at.as_second() >= STEADY_WITHOUT_HEALTHCHECK_S
            });
        Some(running(state) && steady)
    }

    /// Running without a health check, but not up long enough to be judged.
    #[must_use]
    pub fn still_settling(&self, container: &str) -> bool {
        let Ok(found) = self.inspect(container) else {
            return false;
        };
        found["State"].as_object().is_some_and(|state| {
            !state.get("Health").is_some_and(Value::is_object) && running(state)
        })
    }

    /// Pulls strictly by digest.
    pub fn pull(&self, repo: &str, digest: &str) -> Result<(), DockerError> {
        let target = format!(
            "/images/create?fromImage={}&tag={}",
            encode(repo),
            encode(digest)
        );
        let response = self.send(Request::post(&target).timeout(PULL_TIMEOUT), &[])?;
        // The engine reports a failed pull inside a successful answer.
        for line in pytext::splitlines(&response.text()) {
            let Ok(event) = serde_json::from_str::<Value>(line) else {
                continue;
            };
            let error = &event["error"];
            let set =
                !matches!(error, Value::Null | Value::Bool(false)) && error.as_str() != Some("");
            if set {
                let reason = error
                    .as_str()
                    .map_or_else(|| error.to_string(), str::to_owned);
                return Err(DockerError(format!(
                    "pulling {repo}@{digest} failed: {reason}"
                )));
            }
        }
        Ok(())
    }

    pub fn repo_digests(&self, image: &str) -> Result<Vec<String>, DockerError> {
        let found = self.get_json(&format!("/images/{image}/json"))?;
        Ok(found["RepoDigests"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|entry| entry.as_str().map(str::to_owned))
            .collect())
    }

    /// The pulled image really is `repo@digest`.
    pub fn verify_pulled(&self, repo: &str, digest: &str) -> bool {
        let wanted = format!("{repo}@{digest}");
        self.repo_digests(&wanted)
            .is_ok_and(|found| found.contains(&wanted))
    }

    /// The digest from `repo` that `container` runs now; `None` if it cannot be
    /// told, which never counts as a match.
    pub fn current_repo_digest(&self, container: &str, repo: &str) -> Option<String> {
        let found = self.inspect(container).ok()?;
        let image = found["Image"].as_str().filter(|image| !image.is_empty())?;
        let prefix = format!("{repo}@");
        self.repo_digests(image)
            .ok()?
            .iter()
            .find_map(|entry| entry.strip_prefix(&prefix).map(str::to_owned))
    }

    /// Where the replaced `container` is kept.
    #[must_use]
    pub fn previous_name(container: &str) -> String {
        format!("{container}{PREVIOUS_SUFFIX}")
    }

    /// `false` only on the engine's own 404; an error if it cannot be asked, so
    /// that no unanswered question ever leads to a removal.
    pub fn exists(&self, container: &str) -> Result<bool, DockerError> {
        let target = format!("/containers/{container}/json");
        let response = self
            .client
            .send(Request::get(&target).timeout(TIMEOUT))
            .map_err(failed)?;
        if response.status == 404 {
            return Ok(false);
        }
        success(&response, &[])?;
        Ok(true)
    }

    /// `true` only if the engine says so, never when it cannot be asked.
    #[must_use]
    pub fn missing(&self, container: &str) -> bool {
        matches!(self.exists(container), Ok(false))
    }

    fn call(&self, request: Request, also: &[u16]) -> Result<(), DockerError> {
        self.send(request.timeout(RECREATE_TIMEOUT), also).map(drop)
    }

    pub fn start(&self, container: &str) -> Result<(), DockerError> {
        let target = format!("/containers/{container}/start");
        self.call(Request::post(&target), &[304])
    }

    pub fn remove(&self, container: &str) -> Result<(), DockerError> {
        let target = format!("/containers/{container}?force=true");
        self.call(Request::delete(&target), &[404])
    }

    /// Puts the kept container back under its own name (if a swap got that
    /// far) and starts whatever then carries the name.
    pub fn restore(&self, container: &str) -> Result<(), DockerError> {
        let kept = Self::previous_name(container);
        if self.exists(&kept)? {
            self.remove(container)?;
            let target = format!("/containers/{kept}/rename?name={container}");
            self.call(Request::post(&target), &[])?;
        }
        self.start(container)
    }

    /// Replaces `container` with one running `image`, keeping the rest of its
    /// configuration; `env` replaces the environment if given. The old one is
    /// stopped and renamed, not removed; if a step fails it is put back.
    pub fn recreate(
        &self,
        container: &str,
        image: &str,
        env: Option<&[String]>,
    ) -> Result<(), DockerError> {
        let found = self.inspect(container)?;
        let mut config: Map<String, Value> =
            found["Config"].as_object().cloned().unwrap_or_default();
        config.insert("Image".into(), image.into());
        if let Some(env) = env {
            config.insert("Env".into(), env.into());
        }
        let host = found["HostConfig"].clone();
        config.insert(
            "HostConfig".into(),
            if host.is_null() { json!({}) } else { host },
        );

        let kept = Self::previous_name(container);
        self.remove(&kept)?;
        let swap = || {
            let stop = format!("/containers/{container}/stop?t=30");
            self.call(Request::post(&stop), &[304])?;
            let rename = format!("/containers/{container}/rename?name={kept}");
            self.call(Request::post(&rename), &[])?;
            let create = format!("/containers/create?name={container}");
            self.call(
                Request::post(&create).json(Value::Object(config).to_string()),
                &[],
            )?;
            self.start(container)
        };
        swap().inspect_err(|_| {
            if self.restore(container).is_err() {
                warning!("Restoring the previous {container} container failed.");
            }
        })
    }
}

//! The control probe's way to thermoctl (`agent/control_probe.py`). thermoctl
//! keeps every rule of the probe; the agent passes the output number and, from
//! the signed grant, person and grant id, and nothing fleet could word.

use std::path::PathBuf;
use std::time::Duration;

use fleet_protocol::Validate;
use fleet_protocol::maintenance::{ControlProbeOutput, ControlProbeStatusOutput};
use serde::de::DeserializeOwned;
use serde_json::{Value, json};

use crate::http::{Client, Request};
use crate::pytext;
use crate::safe_io;

const PATH: &str = "/api/v1/control-probe";
const TIMEOUT: Duration = Duration::from_secs(5);
const TOKEN_MAX_BYTES: usize = 4096;

/// Why a probe call gave no answer. Stays in the log; fleet gets `tool_failed`.
#[derive(Debug)]
pub struct ProbeError(pub String);

#[derive(Debug, Clone)]
pub struct ProbeClient {
    /// Local configuration; the cloud sets neither this nor the token file.
    pub base_url: String,
    pub token_file: PathBuf,
}

impl ProbeClient {
    fn token(&self) -> Result<String, ProbeError> {
        let unreadable = || ProbeError("token file unreadable".into());
        // Follows links, as the token may be a mounted secret.
        let target = std::fs::canonicalize(&self.token_file).map_err(|_| unreadable())?;
        let bytes = safe_io::read_bytes_safe(&target, TOKEN_MAX_BYTES)
            .ok()
            .flatten()
            .filter(|bytes| bytes.is_ascii() && bytes.len() <= TOKEN_MAX_BYTES)
            .ok_or_else(unreadable)?;
        let text = String::from_utf8(bytes).map_err(|_| unreadable())?;
        let token = pytext::strip(&text);
        if token.is_empty() || token.chars().any(pytext::is_space) {
            return Err(ProbeError("token file does not hold one token".into()));
        }
        Ok(token.to_owned())
    }

    fn call<T: DeserializeOwned + Validate>(
        &self,
        request: Request,
        kind: &str,
    ) -> Result<T, ProbeError> {
        let authorization = format!("Bearer {}", self.token()?);
        let client = Client::local(&self.base_url, None)
            .map_err(|_| ProbeError("invalid thermoctl address".into()))?;
        let response = client
            .send(
                request
                    .header("Authorization", &authorization)
                    .timeout(TIMEOUT),
            )
            .map_err(|error| ProbeError(error.to_string()))?;
        if response.status != 200 {
            // 401/403: token without `control.probe`; 404: thermoctl too old.
            return Err(ProbeError(format!("{PATH} answered {}", response.status)));
        }
        let unexpected = || ProbeError("unexpected answer".into());
        let mut body: Value = serde_json::from_slice(&response.body).map_err(|_| unexpected())?;
        body.as_object_mut()
            .ok_or_else(unexpected)?
            .insert("kind".into(), kind.into());
        let answer: T = serde_json::from_value(body).map_err(|_| unexpected())?;
        answer.validate().map_err(|_| unexpected())?;
        Ok(answer)
    }

    pub fn start(
        &self,
        output: u32,
        person: &str,
        grant_id: &str,
    ) -> Result<ControlProbeOutput, ProbeError> {
        let body = json!({"output": output, "person": person, "grant_id": grant_id});
        self.call(Request::post(PATH).json(body.to_string()), "control_probe")
    }

    pub fn status(&self) -> Result<ControlProbeStatusOutput, ProbeError> {
        self.call(Request::get(PATH), "control_probe_status")
    }
}

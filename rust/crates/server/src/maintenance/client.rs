//! The server's client for the signing service. The server holds the bearer
//! token of the signer and the signature it returns, never a signing key.

use std::fmt;
use std::time::Duration;

use fleet_protocol::maintenance::{MaintenanceGrant, SignedGrant};

const URL_ENV: &str = "FLEET_MAINTENANCE_SIGNER_URL";
const TOKEN_ENV: &str = "FLEET_MAINTENANCE_SIGNER_TOKEN";
const TIMEOUT: Duration = Duration::from_secs(10);
const MAX_ANSWER: u64 = 64 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SignError {
    /// The signer answered and said no (a grant budget is used up).
    Refused,
    Unavailable,
}

#[derive(Clone)]
pub struct SignerClient {
    url: String,
    token: String,
    agent: ureq::Agent,
}

impl fmt::Debug for SignerClient {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("SignerClient").finish_non_exhaustive()
    }
}

impl SignerClient {
    pub fn new(url: &str, token: &str) -> Self {
        let agent = ureq::Agent::config_builder()
            .timeout_global(Some(TIMEOUT))
            .max_redirects(0)
            .max_redirects_will_error(false)
            .http_status_as_error(false)
            .build()
            .into();
        Self {
            url: format!("{}/v1/sign", url.trim_end_matches('/')),
            token: token.to_owned(),
            agent,
        }
    }

    /// `None` when the separate signer is not configured: then no grant can be
    /// issued at all.
    pub fn from_env() -> Option<Self> {
        let value = |name| std::env::var(name).unwrap_or_default().trim().to_owned();
        let (url, token) = (value(URL_ENV), value(TOKEN_ENV));
        (!url.is_empty() && !token.is_empty()).then(|| Self::new(&url, &token))
    }

    fn post(&self, body: &str) -> Result<SignedGrant, SignError> {
        let unavailable = |cause: &str| {
            tracing::error!(cause, "Maintenance signer refused or unreachable");
            SignError::Unavailable
        };
        let mut response = self
            .agent
            .post(&self.url)
            .header("Authorization", &format!("Bearer {}", self.token))
            .content_type("application/json")
            .send(body)
            .map_err(|_| unavailable("not reachable"))?;
        let status = response.status();
        if status.as_u16() == 429 {
            return Err(SignError::Refused);
        }
        if !status.is_success() {
            return Err(unavailable(&format!("HTTP {}", status.as_u16())));
        }
        let answer = response
            .body_mut()
            .with_config()
            .limit(MAX_ANSWER)
            .read_to_vec()
            .map_err(|_| unavailable("answer cut off or too large"))?;
        serde_json::from_slice(&answer).map_err(|_| unavailable("not a signed grant"))
    }

    pub async fn sign(&self, grant: &MaintenanceGrant) -> Result<SignedGrant, SignError> {
        let body = serde_json::to_string(grant).map_err(|_| SignError::Unavailable)?;
        let client = self.clone();
        tokio::task::spawn_blocking(move || client.post(&body))
            .await
            .unwrap_or(Err(SignError::Unavailable))
    }
}

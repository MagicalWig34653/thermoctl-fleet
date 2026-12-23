//! Device registration (port of `agent/registration.py`).

use crate::pytext;

/// Section 3: ask about once a minute whether the landlord has confirmed.
pub const POLL_INTERVAL_S: f64 = 60.0;
const MIN_RETRY_AFTER_S: f64 = 1.0;
const MAX_RETRY_AFTER_S: f64 = 300.0;

/// The server's `Retry-After`, never taken as it is.
pub fn parse_and_clamp_retry_after(raw: Option<&str>, default: f64) -> f64 {
    let parsed = raw.filter(|text| !text.is_empty()).and_then(pytext::float);
    let mut candidate = parsed.unwrap_or(default);
    if !candidate.is_finite() {
        candidate = default;
    }
    if !candidate.is_finite() {
        candidate = POLL_INTERVAL_S;
    }
    candidate.clamp(MIN_RETRY_AFTER_S, MAX_RETRY_AFTER_S)
}

const TOKEN_RANDOM_LENGTH: usize = 43;

/// The apartment named by `agent_<apartment>_<random>`; only used to build the
/// token rotation URL, never to authenticate anything.
pub fn apartment_id_from_token(token: &str) -> Option<String> {
    let rest = token.strip_prefix("agent_")?;
    let split = rest.len().checked_sub(TOKEN_RANDOM_LENGTH)?;
    let random = rest.get(split..)?;
    let apartment = rest.get(..split)?.strip_suffix('_')?;
    let url_safe = random
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
    (url_safe && !apartment.is_empty()).then(|| apartment.to_owned())
}

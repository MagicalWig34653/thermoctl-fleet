//! Registration and token issue. No field may ever carry a private key.

use base64::Engine;
use base64::alphabet;
use base64::engine::{DecodePaddingMode, GeneralPurpose, GeneralPurposeConfig};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::DateTime;
use crate::model::{Validate, ValidationError, ensure, length, non_empty};

pub const ED25519_PUBLIC_KEY_BYTES: usize = 32;
pub const ED25519_SIGNATURE_BYTES: usize = 64;
pub const MIN_NONCE_BYTES: usize = 32;

/// Base64url without padding.
pub fn encode_bytes(raw: &[u8]) -> String {
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(raw)
}

/// Strict: unknown characters are an error. Like the Python side it also takes
/// the standard alphabet and correct padding.
pub fn decode_bytes(encoded: &str) -> Result<Vec<u8>, ValidationError> {
    const ENGINE: GeneralPurpose = GeneralPurpose::new(
        &alphabet::STANDARD,
        GeneralPurposeConfig::new()
            .with_decode_allow_trailing_bits(true)
            .with_decode_padding_mode(DecodePaddingMode::RequireCanonical),
    );
    let mut padded = encoded.replace('-', "+").replace('_', "/");
    let missing = (4 - encoded.chars().count() % 4) % 4;
    padded.extend(std::iter::repeat_n('=', missing));
    ENGINE
        .decode(padded)
        .map_err(|_| ValidationError("not valid unpadded base64url".to_owned()))
}

/// First 40 bits of SHA-256 of the raw public key, in Crockford base32.
pub fn verification_code_for(public_key: &str) -> Result<String, ValidationError> {
    const CROCKFORD: &[u8] = b"0123456789ABCDEFGHJKMNPQRSTVWXYZ";
    let digest = Sha256::digest(decode_bytes(public_key)?);
    let value = digest[..5]
        .iter()
        .fold(0u64, |value, &byte| (value << 8) | u64::from(byte));
    let mut code: String = (0..8)
        .rev()
        .map(|i| char::from(CROCKFORD[((value >> (i * 5)) & 0x1f) as usize]))
        .collect();
    code.insert(4, '-');
    Ok(code)
}

fn is_bracketed_host(host: &str) -> bool {
    if let Some(future) = host.strip_prefix('v') {
        return future.split_once('.').is_some_and(|(version, rest)| {
            !version.is_empty()
                && version.bytes().all(|b| b.is_ascii_hexdigit())
                && !rest.is_empty()
        });
    }
    let (address, zone) = match host.split_once('%') {
        Some((address, zone)) => (address, Some(zone)),
        None => (host, None),
    };
    address.parse::<std::net::Ipv6Addr>().is_ok()
        && zone.is_none_or(|zone| !zone.is_empty() && !zone.contains('%'))
}

/// `(scheme, lowercase host, path without trailing slash)`, split the way
/// Python's `urlsplit` does it.
fn origin_parts(address: &str) -> Result<(String, String, String), ValidationError> {
    let cleaned: String = address
        .trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut rest = cleaned.as_str();
    let mut scheme = String::new();
    if let Some((head, tail)) = rest.split_once(':')
        && head.starts_with(|c: char| c.is_ascii_alphabetic())
        && head
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "+-.".contains(c))
    {
        scheme = head.to_ascii_lowercase();
        rest = tail;
    }
    let mut netloc = "";
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        (netloc, rest) = after.split_at(end);
    }
    let path = rest.split(['?', '#']).next().unwrap_or_default();
    let host_port = netloc.rsplit_once('@').map_or(netloc, |(_, host)| host);
    let (before_bracket, host, after_bracket) = match host_port.split_once('[') {
        Some((before, bracketed)) => {
            let (host, after) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            (before, host, after)
        }
        None => ("", host_port.split(':').next().unwrap_or_default(), ""),
    };
    if netloc.contains(['[', ']']) {
        ensure(
            netloc.contains('[')
                && netloc.contains(']')
                && before_bracket.is_empty()
                && (after_bracket.is_empty() || after_bracket.starts_with(':'))
                && is_bracketed_host(host),
            "address: invalid IPv6 URL",
        )?;
    }
    Ok((
        scheme,
        host.to_lowercase(),
        path.trim_end_matches('/').to_owned(),
    ))
}

/// `agent-registration.json` on the boot partition. The certificate pins of
/// older files are ignored and never written.
///
/// The fallback address comes from this file only, never from the cloud.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct AgentRegistrationFile {
    pub fleet_address: String,
    pub registration_code: String,
    pub fallback_fleet_address: Option<String>,
}

redacted_debug!(AgentRegistrationFile {
    fleet_address,
    fallback_fleet_address
});

/// `public_key` is the device's Ed25519 public key.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct RegistrationRequest {
    pub registration_code: String,
    pub public_key: String,
    pub age_recipient: Option<String>,
}

redacted_debug!(RegistrationRequest {
    public_key,
    age_recipient
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct RegistrationConfirmation {
    pub verification_code: String,
    pub apartment: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct RegistrationAccepted {
    pub registration_id: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct TokenChallenge {
    pub nonce: String,
    pub expires_at: DateTime,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct TokenRequest {
    pub nonce: String,
    pub signature: String,
}

/// `token` is a secret and is left out of `Debug`.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct TokenIssued {
    pub token: String,
}

redacted_debug!(TokenIssued {});

model!(
    AgentRegistrationFile,
    RegistrationRequest,
    RegistrationConfirmation,
    RegistrationAccepted,
    TokenChallenge,
    TokenRequest,
    TokenIssued,
);

impl Validate for AgentRegistrationFile {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("fleet_address", &self.fleet_address)?;
        non_empty("registration_code", &self.registration_code)?;
        let Some(fallback) = &self.fallback_fleet_address else {
            return Ok(());
        };
        non_empty("fallback_fleet_address", fallback)?;
        let (scheme, host, path) = origin_parts(fallback)?;
        ensure(
            scheme == "https" && !host.is_empty(),
            "fallback_fleet_address: must be an https:// address",
        )?;
        let (_, primary_host, primary_path) = origin_parts(&self.fleet_address)?;
        ensure(
            host != primary_host,
            "fallback_fleet_address: must be on a different host",
        )?;
        ensure(
            path == primary_path,
            "fallback_fleet_address: must have the same path prefix",
        )
    }
}

impl Validate for RegistrationRequest {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("registration_code", &self.registration_code)?;
        non_empty("public_key", &self.public_key)?;
        let Some(recipient) = &self.age_recipient else {
            return Ok(());
        };
        length("age_recipient", recipient, 1, 200)?;
        ensure(
            !recipient.contains("AGE-SECRET-KEY-") && recipient.starts_with("age1"),
            "age_recipient: must be an age1... recipient",
        )
    }
}

impl Validate for RegistrationConfirmation {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("verification_code", &self.verification_code)
    }
}

impl Validate for RegistrationAccepted {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("registration_id", &self.registration_id)
    }
}

impl Validate for TokenChallenge {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("nonce", &self.nonce)
    }
}

impl Validate for TokenRequest {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("nonce", &self.nonce)?;
        non_empty("signature", &self.signature)
    }
}

impl Validate for TokenIssued {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("token", &self.token)
    }
}

//! Server settings the device API and the jobs need: environment first, then
//! `fleet_settings`, then the default (`fleet/server_settings.py`).

use std::collections::HashMap;
use std::time::Duration;

use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes256Gcm, Nonce};
use fleet_protocol::registration::decode_bytes;

use crate::store::Store;

pub const TOTP_KEY_ENV: &str = "FLEET_TOTP_KEY";
pub const TOTP_KEY_PREVIOUS_ENV: &str = "FLEET_TOTP_KEY_PREVIOUS";

pub const RETENTION_HEARTBEAT_DAYS: &str = "FLEET_RETENTION_HEARTBEAT_DAYS";
pub const RETENTION_FAULT_DAYS: &str = "FLEET_RETENTION_FAULT_DAYS";
pub const RETENTION_LOG_DAYS: &str = "FLEET_LOG_RETENTION_DAYS";
pub const RETENTION_BUNDLE_DAYS: &str = "FLEET_DIAGNOSTIC_BUNDLE_RETENTION_DAYS";

/// Environment variables by name; a test supplies its own.
#[derive(Clone, Default)]
pub struct Env(HashMap<String, String>);

/// Names only: the values hold keys, passwords and database URLs.
impl std::fmt::Debug for Env {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let mut names: Vec<_> = self.0.keys().collect();
        names.sort();
        f.debug_tuple("Env").field(&names).finish()
    }
}

impl Env {
    /// The process environment. Variables that are not UTF-8 are left out.
    pub fn from_process() -> Self {
        Self(
            std::env::vars_os()
                .filter_map(|(k, v)| Some((k.into_string().ok()?, v.into_string().ok()?)))
                .collect(),
        )
    }

    pub fn from_pairs<const N: usize>(pairs: [(&str, &str); N]) -> Self {
        Self(
            pairs
                .into_iter()
                .map(|(k, v)| (k.to_owned(), v.to_owned()))
                .collect(),
        )
    }

    pub fn get(&self, name: &str) -> Option<&str> {
        self.0.get(name).map(String::as_str)
    }

    /// Docker passes empty entries for unset optional values.
    pub fn non_empty(&self, name: &str) -> Option<&str> {
        self.get(name).filter(|v| !v.is_empty())
    }
}

#[derive(Debug)]
pub struct SettingsError(pub String);

impl std::fmt::Display for SettingsError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for SettingsError {}

impl From<crate::db::DbError> for SettingsError {
    fn from(error: crate::db::DbError) -> Self {
        Self(error.to_string())
    }
}

/// A `FLEET_TOTP_KEY`-shaped value: 32 bytes in base64.
pub fn load_key(env: &Env, name: &str) -> Result<[u8; 32], SettingsError> {
    let raw = env
        .non_empty(name)
        .ok_or_else(|| SettingsError(format!("{name} is not set.")))?;
    decode_bytes(raw)
        .ok()
        .and_then(|bytes| bytes.try_into().ok())
        .ok_or_else(|| SettingsError(format!("{name} must be 32 bytes in base64.")))
}

/// Fails when the key, or a configured previous key, has the wrong shape.
pub fn check_keys(env: &Env) -> Result<(), SettingsError> {
    load_key(env, TOTP_KEY_ENV)?;
    if env.non_empty(TOTP_KEY_PREVIOUS_ENV).is_some() {
        load_key(env, TOTP_KEY_PREVIOUS_ENV)?;
    }
    Ok(())
}

fn decrypt(env: &Env, name: &str, blob: &str) -> Result<String, SettingsError> {
    let failed = || SettingsError(format!("the stored value of {name} cannot be decrypted"));
    let raw = decode_bytes(blob).map_err(|_| failed())?;
    if raw.len() <= 12 {
        return Err(failed());
    }
    let (nonce, ciphertext) = raw.split_at(12);
    let nonce: [u8; 12] = nonce.try_into().map_err(|_| failed())?;
    let context = format!("fleet-setting:{name}");
    let mut keys = vec![load_key(env, TOTP_KEY_ENV)?];
    if env.non_empty(TOTP_KEY_PREVIOUS_ENV).is_some() {
        keys.push(load_key(env, TOTP_KEY_PREVIOUS_ENV)?);
    }
    for key in keys {
        let cipher = Aes256Gcm::new(&key.into());
        let payload = Payload {
            msg: ciphertext,
            aad: context.as_bytes(),
        };
        if let Ok(plain) = cipher.decrypt(&Nonce::from(nonce), payload) {
            return String::from_utf8(plain).map_err(|_| failed());
        }
    }
    Err(failed())
}

/// The effective values of `(name, default, secret)` fields; empty ones are
/// left out.
pub async fn read_settings(
    store: &Store,
    env: &Env,
    fields: &[(&'static str, &str, bool)],
) -> Result<HashMap<&'static str, String>, SettingsError> {
    let from_database: Vec<&str> = fields
        .iter()
        .filter(|(name, _, _)| env.non_empty(name).is_none())
        .map(|(name, _, _)| *name)
        .collect();
    let stored = store.fleet_settings(&from_database).await?;
    let mut values = HashMap::new();
    for &(name, default, secret) in fields {
        let value = match env.non_empty(name) {
            Some(value) => value.to_owned(),
            None => match stored.get(name) {
                Some(value) if secret && !value.is_empty() => decrypt(env, name, value)?,
                Some(value) => value.clone(),
                None => default.to_owned(),
            },
        };
        if !value.is_empty() {
            values.insert(name, value);
        }
    }
    Ok(values)
}

#[derive(Debug, Clone, Copy)]
pub struct RetentionPeriods {
    pub heartbeats: Duration,
    pub faults: Duration,
    pub logs: Duration,
    pub bundles: Duration,
}

const MAX_RETENTION_DAYS: u64 = 3650;

/// Read on every run of the cleanup jobs; a value that is no number or outside
/// the allowed range is an error, never silently the default.
pub async fn retention_periods(
    store: &Store,
    env: &Env,
) -> Result<RetentionPeriods, SettingsError> {
    let fields = [
        (RETENTION_HEARTBEAT_DAYS, "90", false),
        (RETENTION_FAULT_DAYS, "365", false),
        (RETENTION_LOG_DAYS, "14", false),
        (RETENTION_BUNDLE_DAYS, "14", false),
    ];
    let values = read_settings(store, env, &fields).await?;
    let days = |name: &str| -> Result<Duration, SettingsError> {
        values
            .get(name)
            .and_then(|v| v.trim().parse::<u64>().ok())
            .filter(|days| (1..=MAX_RETENTION_DAYS).contains(days))
            .map(|days| Duration::from_secs(days * 86_400))
            .ok_or_else(|| {
                SettingsError(format!(
                    "{name} must be between 1 and {MAX_RETENTION_DAYS} days"
                ))
            })
    };
    Ok(RetentionPeriods {
        heartbeats: days(RETENTION_HEARTBEAT_DAYS)?,
        faults: days(RETENTION_FAULT_DAYS)?,
        logs: days(RETENTION_LOG_DAYS)?,
        bundles: days(RETENTION_BUNDLE_DAYS)?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debug_shows_names_and_no_values() {
        let env = Env::from_pairs([(TOTP_KEY_ENV, "do-not-print"), ("A", "nor-this")]);
        assert_eq!(format!("{env:?}"), r#"Env(["A", "FLEET_TOTP_KEY"])"#);
    }
}

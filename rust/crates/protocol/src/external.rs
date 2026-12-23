//! External thermoctl instances: pairing and status report.

use std::fmt;

use serde::{Deserialize, Serialize};

use crate::DateTime;
use crate::lax::lax;
use crate::model::{Validate, ValidationError, ensure, length, non_empty, range};

pub const PAIRING_CODE_ALPHABET: &str = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
pub const PAIRING_CODE_LENGTH: usize = 12;
pub const PAIRING_CODE_GROUP: usize = 4;
pub const MAX_VERSION_LENGTH: usize = 64;
pub const MAX_ROOM_COUNT: u16 = 500;

/// Canonical form of a typed pairing code, or `None` if it cannot be one.
pub fn normalize_pairing_code(raw: &str) -> Option<String> {
    // Python's `\s` also covers the separators U+001C to U+001F.
    let compact: String = raw
        .chars()
        .filter(|&c| !(c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c) || c == '-'))
        .collect::<String>()
        .to_uppercase();
    (compact.chars().count() == PAIRING_CODE_LENGTH
        && compact.chars().all(|c| PAIRING_CODE_ALPHABET.contains(c)))
    .then_some(compact)
}

/// `ABCDEFGHJK23` to `ABCD-EFGH-JK23`.
pub fn format_pairing_code(canonical: &str) -> String {
    canonical
        .chars()
        .collect::<Vec<_>>()
        .chunks(PAIRING_CODE_GROUP)
        .map(|group| group.iter().collect::<String>())
        .collect::<Vec<_>>()
        .join("-")
}

str_enum!(ExternalPlatform {
    HomeAssistant = "home_assistant",
    Standalone = "standalone",
});

str_enum!(ExternalHealth {
    Ok = "ok",
    Degraded = "degraded",
    Fault = "fault",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ExternalPairRequest {
    #[serde(deserialize_with = "pairing_code")]
    pub pairing_code: String,
    pub thermoctl_version: String,
    pub platform: ExternalPlatform,
}

fn pairing_code<'de, D: serde::Deserializer<'de>>(source: D) -> Result<String, D::Error> {
    let raw = String::deserialize(source)?;
    normalize_pairing_code(&raw).ok_or_else(|| serde::de::Error::custom("not a pairing code"))
}

/// `token` is a secret and is left out of `Debug`.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ExternalPairAccepted {
    #[serde(deserialize_with = "lax")]
    pub instance_id: i64,
    pub token: String,
}

impl fmt::Debug for ExternalPairAccepted {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ExternalPairAccepted")
            .field("instance_id", &self.instance_id)
            .finish_non_exhaustive()
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ExternalStatusReport {
    pub thermoctl_version: String,
    pub platform: ExternalPlatform,
    pub health: ExternalHealth,
    #[serde(deserialize_with = "lax")]
    pub room_count: u16,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ExternalBackupRequestState {
    #[serde(deserialize_with = "lax")]
    pub requested: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self", deny_unknown_fields)]
pub struct ExternalBackupAccepted {
    pub id: String,
    pub received_at: DateTime,
    #[serde(deserialize_with = "lax")]
    pub size_bytes: u64,
    pub content_hash: String,
}

model!(
    ExternalPairRequest,
    ExternalPairAccepted,
    ExternalStatusReport,
    ExternalBackupRequestState,
    ExternalBackupAccepted,
);

impl Validate for ExternalPairRequest {
    fn validate(&self) -> Result<(), ValidationError> {
        ensure(
            normalize_pairing_code(&self.pairing_code).as_deref() == Some(&self.pairing_code),
            "pairing_code: not in canonical form",
        )?;
        length(
            "thermoctl_version",
            &self.thermoctl_version,
            1,
            MAX_VERSION_LENGTH,
        )
    }
}

impl Validate for ExternalPairAccepted {}

impl Validate for ExternalStatusReport {
    fn validate(&self) -> Result<(), ValidationError> {
        length(
            "thermoctl_version",
            &self.thermoctl_version,
            1,
            MAX_VERSION_LENGTH,
        )?;
        range("room_count", self.room_count, 0, MAX_ROOM_COUNT)
    }
}

impl Validate for ExternalBackupRequestState {}

impl Validate for ExternalBackupAccepted {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        range("size_bytes", self.size_bytes, 1, u64::MAX)?;
        length("content_hash", &self.content_hash, 64, 64)
    }
}

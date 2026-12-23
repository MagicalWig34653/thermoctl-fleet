//! Restore: age recipient report, pending restore and its outcome.

use serde::{Deserialize, Serialize};

use crate::lax::lax;
use crate::model::{Validate, ValidationError, length, non_empty};

pub const MAX_KEY_BLOCK_B64_LENGTH: usize = 16384;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct AgeRecipientReport {
    pub recipient: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct PendingRestore {
    pub key_block_b64: String,
    pub operational_backup_id: String,
    pub operational_data_b64: String,
    pub device_config_backup_id: Option<String>,
    pub device_config_b64: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct RestoreResult {
    #[serde(deserialize_with = "lax")]
    pub success: bool,
    pub detail: String,
}

model!(AgeRecipientReport, PendingRestore, RestoreResult);

impl Validate for AgeRecipientReport {
    fn validate(&self) -> Result<(), ValidationError> {
        length("recipient", &self.recipient, 1, 200)
    }
}

impl Validate for PendingRestore {
    fn validate(&self) -> Result<(), ValidationError> {
        length(
            "key_block_b64",
            &self.key_block_b64,
            1,
            MAX_KEY_BLOCK_B64_LENGTH,
        )?;
        non_empty("operational_backup_id", &self.operational_backup_id)?;
        non_empty("operational_data_b64", &self.operational_data_b64)
    }
}

impl Validate for RestoreResult {
    fn validate(&self) -> Result<(), ValidationError> {
        length("detail", &self.detail, 1, 500)
    }
}

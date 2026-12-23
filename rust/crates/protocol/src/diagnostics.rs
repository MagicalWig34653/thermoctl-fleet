//! Diagnostic bundle upload metadata.

use serde::{Deserialize, Serialize};

use crate::DateTime;
use crate::lax::lax;
use crate::model::{Validate, ValidationError, length, non_empty, range};

pub const MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES: u64 = 50_000_000;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct DiagnosticBundleUploadAccepted {
    pub id: String,
    pub command_id: String,
    pub received_at: DateTime,
    #[serde(deserialize_with = "lax")]
    pub size_bytes: u64,
    pub content_hash: String,
}

model!(DiagnosticBundleUploadAccepted);

impl Validate for DiagnosticBundleUploadAccepted {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        non_empty("command_id", &self.command_id)?;
        range(
            "size_bytes",
            self.size_bytes,
            1,
            MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES,
        )?;
        length("content_hash", &self.content_hash, 64, 64)
    }
}

//! Backup upload metadata.

use serde::{Deserialize, Serialize};

use crate::DateTime;
use crate::lax::lax;
use crate::model::{Validate, ValidationError, length, non_empty, range};

pub const MAX_BACKUP_UPLOAD_BYTES: u64 = 200_000_000;
pub const AGE_HEADER_MAGIC: &[u8] = b"age-encryption.org/v1";

str_enum!(BackupKind {
    DeviceConfig = "device_config",
    OperationalData = "operational_data",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct BackupUploadAccepted {
    pub id: String,
    pub kind: BackupKind,
    pub received_at: DateTime,
    #[serde(deserialize_with = "lax")]
    pub size_bytes: u64,
    pub content_hash: String,
}

model!(BackupUploadAccepted);

impl Validate for BackupUploadAccepted {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        range("size_bytes", self.size_bytes, 1, MAX_BACKUP_UPLOAD_BYTES)?;
        length("content_hash", &self.content_hash, 64, 64)
    }
}

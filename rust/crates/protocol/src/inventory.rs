//! Property, apartment, device, assignment. No tenant names or contacts.

use serde::{Deserialize, Serialize};

use crate::lax::lax;
use crate::model::{Validate, ValidationError, non_empty};
use crate::{Date, DateTime};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Property {
    pub name: String,
    pub address: String,
    pub notes: Option<String>,
}

str_enum!(ApartmentState {
    Occupied = "occupied",
    Vacant = "vacant",
    Renovating = "renovating",
    Retired = "retired",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Apartment {
    pub id: String,
    pub label: String,
    pub floor: Option<String>,
    pub orientation: Option<String>,
    pub state: ApartmentState,
    #[serde(deserialize_with = "lax")]
    pub heating_circuits: u64,
    /// The agent rejects `open_access` without it.
    #[serde(default, deserialize_with = "lax")]
    pub pilot_mode: bool,
}

str_enum!(DeviceLifecycle {
    Registered = "registered",
    Prepared = "prepared",
    Reported = "reported",
    InService = "in_service",
    InStorage = "in_storage",
    Faulty = "faulty",
    Decommissioned = "decommissioned",
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Device {
    pub id: String,
    pub model: String,
    pub acquisition_date: Date,
    pub public_key_fingerprint: String,
    pub image_version: String,
    pub watchdog_version: String,
    pub state: DeviceLifecycle,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(remote = "Self")]
pub struct Assignment {
    pub device_id: String,
    pub apartment_id: String,
    pub from_: DateTime,
    pub until: Option<DateTime>,
    pub reason: String,
}

model!(Property, Apartment, Device, Assignment);

impl Validate for Property {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("name", &self.name)?;
        non_empty("address", &self.address)
    }
}

impl Validate for Apartment {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        non_empty("label", &self.label)
    }
}

impl Validate for Device {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("id", &self.id)?;
        non_empty("model", &self.model)?;
        non_empty("public_key_fingerprint", &self.public_key_fingerprint)?;
        non_empty("image_version", &self.image_version)?;
        non_empty("watchdog_version", &self.watchdog_version)
    }
}

impl Validate for Assignment {
    fn validate(&self) -> Result<(), ValidationError> {
        non_empty("device_id", &self.device_id)?;
        non_empty("apartment_id", &self.apartment_id)?;
        non_empty("reason", &self.reason)
    }
}

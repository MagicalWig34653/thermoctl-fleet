//! Shared contract between fleet and agent, ported from the Python `protocol/`
//! package: one module per Python module.
//!
//! Deserializing validates like the pydantic models do, including their lax
//! type coercions. Serializing validates too, so an invalid value built in
//! Rust cannot be sent. Error texts never quote the input.

#[macro_use]
mod model;
mod lax;
mod time;

pub mod backups;
pub mod commands;
pub mod desired_state;
pub mod diagnostics;
pub mod events;
pub mod external;
pub mod heartbeat;
pub mod inventory;
pub mod maintenance;
pub mod registration;
pub mod restore;
pub mod version;
pub mod zigbee_topology;

pub use model::{Validate, ValidationError};
pub use time::{Date, DateTime, TimeOfDay};

pub use backups::{AGE_HEADER_MAGIC, BackupKind, BackupUploadAccepted, MAX_BACKUP_UPLOAD_BYTES};
pub use commands::{Command, CommandResult, CommandType, LogExcerpt};
pub use desired_state::{
    DesiredState, DesiredStateEvent, DesiredStateOutcomeReport, ServiceState, Services,
    UpdateWindow, Z2mExternalConfig,
};
pub use diagnostics::{DiagnosticBundleUploadAccepted, MAX_DIAGNOSTIC_BUNDLE_UPLOAD_BYTES};
pub use events::{Event, FaultEvent, fault_event_from_event, fault_kind_from_key};
pub use heartbeat::{
    ControlState, DeviceState, FaultKind, Heartbeat, MAX_PER_DEVICE_ENTRIES, OpenFault,
    PerDeviceState, SystemState, ThermoctlState,
};
pub use inventory::{Apartment, ApartmentState, Assignment, Device, DeviceLifecycle, Property};
pub use registration::{
    AgentRegistrationFile, RegistrationAccepted, RegistrationConfirmation, RegistrationRequest,
    TokenChallenge, TokenIssued, TokenRequest, verification_code_for,
};
pub use restore::{AgeRecipientReport, PendingRestore, RestoreResult};
pub use version::PROTOCOL_VERSION;

//! The gateway agent, ported from the Python `agent/` package: one module per
//! Python module (`loop.py` is split by concern).
//!
//! Behaviour on the wire and on disk is the Python agent's, so that either one
//! can take over the other's data directory.

#[macro_use]
pub mod log;
pub mod age_identity;
pub mod backup;
pub mod cli;
pub mod commands;
pub mod control_probe;
pub mod docker;
pub mod encryption;
pub mod endpoints;
pub mod execute;
pub mod gateway_config;
pub mod heartbeat;
pub mod http;
pub mod log_filter;
pub mod maintenance;
pub mod pytext;
pub mod reauth_backoff;
pub mod reconcile;
pub mod registration;
pub mod restore;
pub mod run;
pub mod safe_io;
pub mod sources;
pub mod state;
pub mod storage_wear;
pub mod sync;
pub mod thermoctl_reader;
pub mod token_rotation;
pub mod zigbee_report;

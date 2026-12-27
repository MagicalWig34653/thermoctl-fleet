//! The fleet server, device side: a port of `fleet/` that runs on the schema
//! the Python migrations create.

pub mod alarms;
pub mod api;
pub mod auth;
pub mod blobs;
pub mod config;
pub mod crypto;
pub mod db;
pub mod jobs;
pub mod maintenance;
pub mod notify;
mod pyjson;
pub mod rollout;
pub mod server;
pub mod settings;
pub mod store;
pub mod time;
pub mod ui;

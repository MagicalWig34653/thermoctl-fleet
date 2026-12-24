//! External Zigbee2MQTT broker (port of `agent/gateway_config.py`): whether the
//! fleet's values are acceptable on this apartment, and the environment of the
//! thermoctl container they turn into.

use std::collections::HashSet;
use std::path::Path;

use fleet_protocol::Z2mExternalConfig;

use crate::{pytext, safe_io};

const PREFIX: &str = "THERMOCTL_Z2M_EXTERNAL_";

/// The variables the fleet manages. Deliberately not `PASSWORD`.
const MANAGED: [&str; 10] = [
    "HOST",
    "PORT",
    "TLS",
    "CA_CERT",
    "USERNAME",
    "PASSWORD_FILE",
    "CLIENT_ID",
    "BASE_TOPIC",
    "DEVICES",
    "ALLOW_SWITCHING",
];

/// A file named by the cloud is only accepted below this directory.
pub const SECRETS_DIR: &str = "/run/secrets/";

/// One host per line, `#` starts a comment. Only someone with access to the
/// base station can create it.
pub const DEFAULT_HOSTS_RELEASE_PATH: &str = "/var/lib/thermoctl-agent/z2m-external-hosts";

/// `json.dumps(devices, ensure_ascii=False)`, with its space after each comma.
fn python_list(items: &[String]) -> String {
    let quoted: Vec<String> = items
        .iter()
        .map(|item| serde_json::Value::String(item.clone()).to_string())
        .collect();
    format!("[{}]", quoted.join(", "))
}

pub fn managed_env(config: &Z2mExternalConfig) -> Vec<(String, String)> {
    if !config.enabled() {
        return Vec::new();
    }
    let flag = |value: bool| if value { "true" } else { "false" }.to_owned();
    let mut env = vec![
        ("HOST", config.host.clone()),
        ("PORT", config.port.to_string()),
        ("TLS", flag(config.tls)),
        ("BASE_TOPIC", config.base_topic.clone()),
        ("DEVICES", python_list(&config.devices)),
        ("ALLOW_SWITCHING", flag(config.allow_switching)),
    ];
    let optional = [
        ("CA_CERT", &config.ca_cert),
        ("USERNAME", &config.username),
        ("PASSWORD_FILE", &config.password_file),
        ("CLIENT_ID", &config.client_id),
    ];
    env.extend(
        optional
            .into_iter()
            .filter_map(|(name, value)| Some((name, value.clone()?))),
    );
    env.into_iter()
        .map(|(name, value)| (format!("{PREFIX}{name}"), value))
        .collect()
}

fn is_managed(key: &str) -> bool {
    key.strip_prefix(PREFIX)
        .is_some_and(|name| MANAGED.contains(&name))
}

/// The managed variables a container currently has (`Config.Env` entries).
pub fn managed_env_of(current: &[String]) -> Vec<(String, String)> {
    let mut found: Vec<(String, String)> = Vec::new();
    for (key, value) in current.iter().filter_map(|entry| entry.split_once('=')) {
        if !is_managed(key) {
            continue;
        }
        match found.iter_mut().find(|(name, _)| name == key) {
            Some(existing) => existing.1 = value.to_owned(),
            None => found.push((key.to_owned(), value.to_owned())),
        }
    }
    found
}

/// Equality as of two dictionaries: the order says nothing.
pub fn same_env(left: &[(String, String)], right: &[(String, String)]) -> bool {
    left.len() == right.len() && left.iter().all(|pair| right.contains(pair))
}

/// `current` with the managed variables replaced; every other one is kept.
pub fn merge_env(current: &[String], managed: &[(String, String)]) -> Vec<String> {
    let kept = current
        .iter()
        .filter(|entry| !is_managed(entry.split('=').next().unwrap_or_default()))
        .cloned();
    kept.chain(managed.iter().map(|(key, value)| format!("{key}={value}")))
        .collect()
}

fn released_hosts(path: &Path) -> HashSet<String> {
    let Ok(Some(text)) = safe_io::read_text_safe(path) else {
        return HashSet::new();
    };
    pytext::splitlines(&text)
        .into_iter()
        .map(|line| pytext::strip(line.split('#').next().unwrap_or_default()).to_lowercase())
        .filter(|entry| !entry.is_empty())
        .collect()
}

fn is_mounted(path: &str, mounts: &[String]) -> bool {
    mounts.iter().any(|mount| {
        path == mount || path.starts_with(&format!("{}/", mount.trim_end_matches('/')))
    })
}

/// `Err` carries the reason that is reported back to the fleet.
pub fn check_config(
    config: &Z2mExternalConfig,
    mounts: &[String],
    hosts_release_path: &Path,
) -> Result<(), String> {
    if !config.enabled() {
        return Ok(());
    }
    if !released_hosts(hosts_release_path).contains(&config.host.to_lowercase()) {
        return Err(format!(
            "external Zigbee2MQTT host '{}' is not released on this apartment (not listed in {}) \
             -- nothing applied.",
            config.host,
            hosts_release_path.display()
        ));
    }
    for (label, path) in [
        ("password_file", &config.password_file),
        ("ca_cert", &config.ca_cert),
    ] {
        let Some(path) = path else { continue };
        if !path.starts_with(SECRETS_DIR) {
            return Err(format!(
                "{label} '{path}' is outside {SECRETS_DIR} -- nothing applied."
            ));
        }
        if !is_mounted(path, mounts) {
            return Err(format!(
                "{label} '{path}' is not mounted into the thermoctl container -- nothing applied."
            ));
        }
    }
    Ok(())
}

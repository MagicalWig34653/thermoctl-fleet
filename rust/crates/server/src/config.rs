//! What the server reads from the environment once, at start.

use std::net::IpAddr;
use std::time::Duration;

use crate::settings::{Env, SettingsError};
use crate::store::ThrottleLimits;

const MINUTES_15: f64 = 900.0;

#[derive(Debug, Clone, Copy)]
pub struct Throttle {
    pub purpose: &'static str,
    pub limits: ThrottleLimits,
}

#[derive(Debug, Clone)]
pub struct ServerConfig {
    pub max_heartbeat_body: usize,
    pub max_heartbeat_batch_body: usize,
    pub ping_interval: Duration,
    pub register: Throttle,
    pub challenge: Throttle,
    pub token: Throttle,
    pub rotation: Throttle,
    /// Networks whose `X-Forwarded-For` is believed.
    trusted_proxies: Vec<(IpAddr, u8)>,
    pub ui: UiConfig,
}

/// The login limits of `fleet/ui_auth.py`.
#[derive(Debug, Clone, Copy)]
pub struct UiConfig {
    pub lockout_threshold: i64,
    pub lockout_window: Duration,
    pub lockout_duration: Duration,
    pub address: ThrottleLimits,
    /// Per address for passkey options before the login, per account after.
    pub passkey_options: ThrottleLimits,
    pub session_lifetime: Duration,
    pub session_idle: Duration,
}

fn number<T: std::str::FromStr>(env: &Env, name: &str, default: T) -> Result<T, SettingsError> {
    match env.non_empty(name).map(str::trim).filter(|v| !v.is_empty()) {
        None => Ok(default),
        Some(text) => text
            .parse()
            .map_err(|_| SettingsError(format!("{name} is not a number"))),
    }
}

pub fn seconds(env: &Env, name: &str, default: f64) -> Result<Duration, SettingsError> {
    let value = number(env, name, default)?;
    Duration::try_from_secs_f64(value)
        .map_err(|_| SettingsError(format!("{name} is not a number of seconds")))
}

fn positive(env: &Env, name: &str, default: usize) -> Result<usize, SettingsError> {
    match number(env, name, default)? {
        0 => Err(SettingsError(format!(
            "{name} must be a positive number of bytes."
        ))),
        value => Ok(value),
    }
}

/// `address` or `address/prefix`; host bits are allowed.
fn network(entry: &str) -> Option<(IpAddr, u8)> {
    let (address, prefix) = match entry.split_once('/') {
        Some((address, prefix)) => (address, Some(prefix)),
        None => (entry, None),
    };
    let address: IpAddr = address.parse().ok()?;
    let bits = if address.is_ipv4() { 32 } else { 128 };
    let prefix = match prefix {
        Some(prefix) => prefix.parse().ok().filter(|p| *p <= bits)?,
        None => bits,
    };
    Some((address, prefix))
}

/// A comma separated list; a malformed entry is left out, with a warning.
pub fn networks(list: &str) -> Vec<(IpAddr, u8)> {
    list.split(',')
        .map(str::trim)
        .filter(|entry| !entry.is_empty())
        .filter_map(|entry| {
            let parsed = network(entry);
            if parsed.is_none() {
                tracing::warn!("Ignoring a malformed trusted proxy entry: {entry:?}");
            }
            parsed
        })
        .collect()
}

/// Whether `address` is in one of them, also as an IPv4-mapped address.
pub fn in_networks(networks: &[(IpAddr, u8)], address: IpAddr) -> bool {
    let mapped = match address {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4),
        IpAddr::V4(_) => None,
    };
    networks
        .iter()
        .any(|&network| contains(network, address) || mapped.is_some_and(|m| contains(network, m)))
}

fn contains((base, prefix): (IpAddr, u8), address: IpAddr) -> bool {
    match (base, address) {
        (IpAddr::V4(base), IpAddr::V4(address)) => {
            let shift = 32 - u32::from(prefix);
            u32::from(base).checked_shr(shift) == u32::from(address).checked_shr(shift)
        }
        (IpAddr::V6(base), IpAddr::V6(address)) => {
            let shift = 128 - u32::from(prefix);
            u128::from(base).checked_shr(shift) == u128::from(address).checked_shr(shift)
        }
        _ => false,
    }
}

impl ServerConfig {
    pub fn from_env(env: &Env) -> Result<Self, SettingsError> {
        let throttle = |purpose, prefix: &str, threshold| -> Result<Throttle, SettingsError> {
            Ok(Throttle {
                purpose,
                limits: ThrottleLimits {
                    threshold: number(env, &format!("{prefix}_THRESHOLD"), threshold)?,
                    window: seconds(env, &format!("{prefix}_WINDOW_S"), MINUTES_15)?,
                    duration: seconds(env, &format!("{prefix}_DURATION_S"), MINUTES_15)?,
                },
            })
        };
        let fixed = |purpose| Throttle {
            purpose,
            limits: ThrottleLimits {
                threshold: 10,
                window: Duration::from_secs(900),
                duration: Duration::from_secs(900),
            },
        };
        let day = Duration::from_secs(86_400);
        let quarter = Duration::from_secs(900);
        let limits = |threshold| ThrottleLimits {
            threshold,
            window: quarter,
            duration: quarter,
        };
        let ui = UiConfig {
            lockout_threshold: number(env, "FLEET_UI_LOCKOUT_THRESHOLD", 50)?,
            lockout_window: day,
            lockout_duration: seconds(env, "FLEET_UI_LOCKOUT_DURATION_S", 3600.0)?,
            address: limits(number(env, "FLEET_UI_IP_THROTTLE_THRESHOLD", 5)?),
            passkey_options: limits(number(env, "FLEET_UI_WEBAUTHN_BEGIN_THRESHOLD", 30)?),
            session_lifetime: seconds(env, "FLEET_UI_SESSION_ABSOLUTE_LIFETIME_S", 43_200.0)?,
            session_idle: seconds(env, "FLEET_UI_SESSION_IDLE_TIMEOUT_S", 3600.0)?,
        };
        Ok(Self {
            ui,
            max_heartbeat_body: positive(env, "FLEET_MAX_HEARTBEAT_BODY_BYTES", 64 * 1024)?,
            max_heartbeat_batch_body: positive(
                env,
                "FLEET_MAX_HEARTBEAT_BATCH_BODY_BYTES",
                4 * 1024 * 1024,
            )?,
            ping_interval: seconds(env, "FLEET_COMMANDS_SSE_PING_INTERVAL_S", 15.0)?
                // A huge value must not overflow the next ping's time.
                .clamp(Duration::from_millis(100), Duration::from_secs(86_400)),
            register: throttle("register", "FLEET_REGISTRATION_THROTTLE", 10)?,
            challenge: throttle("challenge", "FLEET_REGISTRATION_CHALLENGE_THROTTLE", 30)?,
            token: fixed("token"),
            rotation: fixed("token_rotation"),
            trusted_proxies: networks(env.get("FLEET_UI_TRUSTED_PROXIES").unwrap_or_default()),
        })
    }

    /// The networks named in the environment.
    pub fn trusted_proxies(&self) -> &[(IpAddr, u8)] {
        &self.trusted_proxies
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_absurd_ping_interval_is_capped() {
        let env = Env::from_pairs([("FLEET_COMMANDS_SSE_PING_INTERVAL_S", "1e18")]);
        let config = ServerConfig::from_env(&env).unwrap();
        assert_eq!(config.ping_interval, Duration::from_secs(86_400));
    }

    #[test]
    fn trusted_proxies_accept_addresses_and_networks() {
        let env = Env::from_pairs([("FLEET_UI_TRUSTED_PROXIES", "192.0.2.7/24, nonsense, ::1")]);
        let config = ServerConfig::from_env(&env).unwrap();
        assert!(in_networks(
            config.trusted_proxies(),
            "192.0.2.200".parse().unwrap()
        ));
        assert!(in_networks(
            config.trusted_proxies(),
            "::ffff:192.0.2.1".parse().unwrap()
        ));
        assert!(in_networks(
            config.trusted_proxies(),
            "::1".parse().unwrap()
        ));
        assert!(!in_networks(
            config.trusted_proxies(),
            "198.51.100.1".parse().unwrap()
        ));
    }
}

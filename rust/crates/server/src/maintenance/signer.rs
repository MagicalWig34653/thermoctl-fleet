//! The separate signing service (`fleet/maintenance_signer.py`): its own
//! process (`fleet-maintenance-signer`), its own key file, its own append-only
//! audit log. It enforces the grant rules on its own and keeps an hourly budget
//! for shell and probe grants.
//!
//! This is the only module of the crate that touches a private key. The fleet
//! server never calls into it.

use std::io::Write;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

use axum::Router;
use axum::extract::{Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::response::Response;
use axum::routing::{get, post};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use ed25519_dalek::{Signer, SigningKey};
use fleet_protocol::DateTime;
use fleet_protocol::maintenance::{
    MaintenanceGrant, SignedGrant, ToolClass, encode_signature, grant_signing_message,
};
use jiff::Timestamp;

use crate::api::{ApiError, ApiResult, JsonBody, json_response};
use crate::crypto;
use crate::pyjson::{Json, dumps};
use crate::time::Micros;

pub const DEFAULT_MAX_SHELL_GRANTS_PER_HOUR: i64 = 4;
pub const DEFAULT_MAX_FIX_GRANTS_PER_HOUR: i64 = 4;
/// How far `not_before` may lie from the signer's own clock.
const START_TOLERANCE: Duration = Duration::from_secs(5 * 60);
const BUDGET_WINDOW: Duration = Duration::from_secs(3600);
const TOKEN_ENV: &str = "FLEET_MAINTENANCE_SIGNER_TOKEN";
const MIN_TOKEN_CHARS: usize = 24;

/// `SEQUENCE { version 0, Ed25519, OCTET STRING { OCTET STRING { seed } } }`.
const PKCS8_PREFIX: [u8; 16] = [
    0x30, 0x2e, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x04, 0x22, 0x04, 0x20,
];
const PEM_BEGIN: &str = "-----BEGIN PRIVATE KEY-----";
const PEM_END: &str = "-----END PRIVATE KEY-----";

pub struct SigningService {
    key: SigningKey,
    token: String,
    audit_log: PathBuf,
    max_shell: i64,
    max_fix: i64,
    /// Count, sign and append as one step, so parallel requests cannot overrun
    /// the budget.
    lock: Mutex<()>,
}

pub fn public_key_text(key: &SigningKey) -> String {
    encode_signature(&key.verifying_key().to_bytes())
}

pub fn sign_grant(key: &SigningKey, grant: &MaintenanceGrant) -> serde_json::Result<SignedGrant> {
    let payload = serde_json::to_string(grant)?;
    let signature = key.sign(&grant_signing_message(&payload));
    Ok(SignedGrant {
        payload,
        signature: encode_signature(&signature.to_bytes()),
    })
}

/// An unencrypted PKCS#8 PEM file holding an Ed25519 key.
pub fn load_private_key(path: &Path) -> Result<SigningKey, String> {
    let refused = || format!("{} is not an Ed25519 private key.", path.display());
    let text = std::fs::read_to_string(path)
        .map_err(|error| format!("cannot read {}: {}", path.display(), error.kind()))?;
    let body: String = text
        .split_once(PEM_BEGIN)
        .and_then(|(_, rest)| rest.split_once(PEM_END))
        .map(|(body, _)| body.split_whitespace().collect())
        .ok_or_else(refused)?;
    let der = STANDARD.decode(body).map_err(|_| refused())?;
    let seed: [u8; 32] = der
        .strip_prefix(&PKCS8_PREFIX[..])
        .and_then(|seed| seed.try_into().ok())
        .ok_or_else(refused)?;
    Ok(SigningKey::from_bytes(&seed))
}

/// Writes a new key, readable by the owner only, never over an existing file.
/// Returns the public key text for the gateways.
pub fn generate_private_key(path: &Path) -> Result<String, String> {
    use std::os::unix::fs::OpenOptionsExt;

    let seed = crypto::random_bytes::<32>().map_err(|_| "no randomness".to_owned())?;
    let key = SigningKey::from_bytes(&seed);
    let der = [&PKCS8_PREFIX[..], &seed].concat();
    let pem = format!("{PEM_BEGIN}\n{}\n{PEM_END}\n", STANDARD.encode(der));
    std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
        .and_then(|mut file| file.write_all(pem.as_bytes()))
        .map_err(|error| format!("cannot write {}: {}", path.display(), error.kind()))?;
    Ok(public_key_text(&key))
}

/// `datetime.isoformat()` of an aware value.
fn isoformat(value: &DateTime) -> String {
    let local = value.local();
    let mut out = format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
        local.year(),
        local.month(),
        local.day(),
        local.hour(),
        local.minute(),
        local.second()
    );
    let micros = local.subsec_nanosecond() / 1000;
    if micros != 0 {
        out.push_str(&format!(".{micros:06}"));
    }
    if let Some(offset) = value.offset_minutes() {
        let sign = if offset < 0 { '-' } else { '+' };
        let offset = offset.unsigned_abs();
        out.push_str(&format!("{sign}{:02}:{:02}", offset / 60, offset % 60));
    }
    out
}

fn class_names(grant: &MaintenanceGrant) -> Vec<Json> {
    grant.classes.iter().map(|c| c.as_str().into()).collect()
}

/// Grants of `class` signed after `since`, counted in the signer's own log. A
/// line that cannot be read is an error: the caller then refuses.
fn signed_since(audit_log: &Path, since: Micros, class: ToolClass) -> Result<i64, ()> {
    match audit_log.try_exists() {
        Ok(true) => {}
        Ok(false) => return Ok(0),
        Err(_) => return Err(()),
    }
    let text = std::fs::read_to_string(audit_log).map_err(|_| ())?;
    let mut count = 0;
    for line in text.lines().filter(|line| !line.trim().is_empty()) {
        let entry: serde_json::Value = serde_json::from_str(line).map_err(|_| ())?;
        let signed_at: Timestamp = entry["signed_at"]
            .as_str()
            .ok_or(())?
            .parse()
            .map_err(|_| ())?;
        let classes = entry["classes"].as_array().ok_or(())?;
        if classes.iter().any(|c| c == class.as_str()) && signed_at.as_microsecond() > since.0 {
            count += 1;
        }
    }
    Ok(count)
}

impl SigningService {
    pub fn new(
        key: SigningKey,
        token: String,
        audit_log: PathBuf,
        max_shell: i64,
        max_fix: i64,
    ) -> Self {
        Self {
            key,
            token,
            audit_log,
            max_shell,
            max_fix,
            lock: Mutex::new(()),
        }
    }

    fn authorized(&self, headers: &HeaderMap) -> bool {
        let value: String = headers
            .get(header::AUTHORIZATION)
            .map(|v| v.as_bytes().iter().map(|&b| char::from(b)).collect())
            .unwrap_or_default();
        let presented = value.strip_prefix("Bearer ").unwrap_or(&value);
        // Compared as digests, so that the time does not depend on the token.
        crypto::hash_token(presented) == crypto::hash_token(&self.token)
    }

    fn append(&self, grant: &MaintenanceGrant, now: Micros) -> std::io::Result<()> {
        let entry = Json::Object(vec![
            ("signed_at", now.isoformat_utc().as_str().into()),
            ("grant_id", grant.grant_id.as_str().into()),
            ("apartment_id", grant.apartment_id.as_str().into()),
            ("person", grant.person.as_str().into()),
            ("classes", Json::Array(class_names(grant))),
            ("expires_at", isoformat(&grant.expires_at).as_str().into()),
        ]);
        let line = dumps(&entry) + "\n";
        std::fs::OpenOptions::new()
            .append(true)
            .create(true)
            .open(&self.audit_log)?
            .write_all(line.as_bytes())
    }

    /// Everything after the caller is authenticated and the body is a grant.
    pub fn sign(&self, grant: &MaintenanceGrant, now: Micros) -> Result<SignedGrant, ApiError> {
        let start = grant.not_before.instant().map(|t| t.as_microsecond());
        if start.is_none_or(|t| u128::from(t.abs_diff(now.0)) > START_TOLERANCE.as_micros()) {
            return Err(ApiError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "A grant starts now.",
            ));
        }
        let _one_at_a_time = self.lock.lock().unwrap_or_else(PoisonError::into_inner);
        for (class, budget) in [
            (ToolClass::Shell, self.max_shell),
            (ToolClass::Fix, self.max_fix),
        ] {
            if !grant.classes.contains(&class) {
                continue;
            }
            let recent =
                signed_since(&self.audit_log, now.minus(BUDGET_WINDOW), class).map_err(|()| {
                    ApiError::new(
                        StatusCode::SERVICE_UNAVAILABLE,
                        "Signer audit log unreadable.",
                    )
                })?;
            if recent >= budget {
                return Err(ApiError::new(
                    StatusCode::TOO_MANY_REQUESTS,
                    format!("{} grant budget for this hour used up.", class.as_str()),
                ));
            }
        }
        let signed = sign_grant(&self.key, grant).map_err(ApiError::internal)?;
        // No log entry, no signature handed out.
        self.append(grant, now)?;
        Ok(signed)
    }
}

async fn sign_route(State(service): State<Arc<SigningService>>, request: Request) -> ApiResult {
    let (parts, body) = request.into_parts();
    let body = JsonBody::read(&parts.headers, body).await?;
    let grant: MaintenanceGrant = body.model()?;
    if !service.authorized(&parts.headers) {
        return Err(ApiError::new(StatusCode::UNAUTHORIZED, "Not authorized."));
    }
    let signed = tokio::task::spawn_blocking(move || service.sign(&grant, Micros::now()))
        .await
        .map_err(ApiError::internal)??;
    Ok(json_response(StatusCode::OK, &signed))
}

async fn public_key_route(State(service): State<Arc<SigningService>>) -> Response {
    json_response(
        StatusCode::OK,
        &serde_json::json!({"public_key": public_key_text(&service.key)}),
    )
}

pub fn router(service: Arc<SigningService>) -> Router {
    Router::new()
        .route("/v1/sign", post(sign_route))
        .route("/v1/public-key", get(public_key_route))
        .with_state(service)
}

const USAGE: &str = "usage: fleet-maintenance-signer keygen --out FILE
       fleet-maintenance-signer serve --key FILE --audit-log FILE [--host ADDRESS]
           [--port PORT] [--max-shell-grants-per-hour N] [--max-fix-grants-per-hour N]";

#[derive(Debug, PartialEq, Eq)]
enum Command {
    Keygen {
        out: PathBuf,
    },
    Serve {
        key: PathBuf,
        audit_log: PathBuf,
        host: String,
        port: u16,
        max_shell: i64,
        max_fix: i64,
    },
}

fn parse(args: &[String]) -> Option<Command> {
    let (command, rest) = args.split_first()?;
    let allowed: &[&str] = match command.as_str() {
        "keygen" => &["--out"],
        "serve" => &[
            "--key",
            "--audit-log",
            "--host",
            "--port",
            "--max-shell-grants-per-hour",
            "--max-fix-grants-per-hour",
        ],
        _ => return None,
    };
    let mut values = std::collections::HashMap::new();
    let mut rest = rest.iter();
    while let Some(argument) = rest.next() {
        let (name, value) = match argument.split_once('=') {
            Some((name, value)) => (name, value.to_owned()),
            None => (argument.as_str(), rest.next()?.clone()),
        };
        if !allowed.contains(&name) {
            return None;
        }
        values.insert(name.to_owned(), value);
    }
    let number = |name: &str, default: i64| match values.get(name) {
        Some(text) => text.parse().ok(),
        None => Some(default),
    };
    if command == "keygen" {
        return Some(Command::Keygen {
            out: values.get("--out")?.into(),
        });
    }
    Some(Command::Serve {
        key: values.get("--key")?.into(),
        audit_log: values.get("--audit-log")?.into(),
        host: values
            .get("--host")
            .cloned()
            .unwrap_or_else(|| "127.0.0.1".to_owned()),
        port: u16::try_from(number("--port", 8790)?).ok()?,
        max_shell: number(
            "--max-shell-grants-per-hour",
            DEFAULT_MAX_SHELL_GRANTS_PER_HOUR,
        )?,
        max_fix: number("--max-fix-grants-per-hour", DEFAULT_MAX_FIX_GRANTS_PER_HOUR)?,
    })
}

/// The whole `fleet-maintenance-signer` program; returns the exit code.
pub async fn run(args: &[String]) -> u8 {
    let fail = |message: &str, code: u8| {
        let _ = writeln!(std::io::stderr(), "{message}");
        code
    };
    match parse(args) {
        None => fail(USAGE, 2),
        Some(Command::Keygen { out }) => match generate_private_key(&out) {
            Ok(public) => u8::from(writeln!(std::io::stdout(), "{public}").is_err()),
            Err(message) => fail(&message, 1),
        },
        Some(Command::Serve {
            key,
            audit_log,
            host,
            port,
            max_shell,
            max_fix,
        }) => {
            let token = std::env::var(TOKEN_ENV).unwrap_or_default();
            if token.chars().count() < MIN_TOKEN_CHARS {
                return fail(
                    "FLEET_MAINTENANCE_SIGNER_TOKEN (at least 24 characters) is required.",
                    2,
                );
            }
            let key = match load_private_key(&key) {
                Ok(key) => key,
                Err(message) => return fail(&message, 1),
            };
            let service = SigningService::new(key, token, audit_log, max_shell, max_fix);
            match serve(Arc::new(service), &host, port).await {
                Ok(()) => 0,
                Err(error) => fail(&format!("cannot serve: {}", error.kind()), 1),
            }
        }
    }
}

async fn serve(service: Arc<SigningService>, host: &str, port: u16) -> std::io::Result<()> {
    let listener = tokio::net::TcpListener::bind((host, port)).await?;
    let address: SocketAddr = listener.local_addr()?;
    tracing::info!(%address, "Maintenance signer listening");
    axum::serve(listener, router(service)).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn arguments_like_the_python_program() {
        let args = |text: &str| text.split(' ').map(str::to_owned).collect::<Vec<_>>();
        assert_eq!(
            parse(&args("serve --key k --audit-log=a --port 9")),
            Some(Command::Serve {
                key: "k".into(),
                audit_log: "a".into(),
                host: "127.0.0.1".into(),
                port: 9,
                max_shell: 4,
                max_fix: 4,
            })
        );
        assert_eq!(
            parse(&args("keygen --out k")),
            Some(Command::Keygen { out: "k".into() })
        );
        for bad in [
            "serve --key k",
            "keygen",
            "keygen --key k",
            "sign",
            "serve --port x",
        ] {
            assert_eq!(parse(&args(bad)), None, "{bad}");
        }
    }

    #[test]
    fn isoformat_keeps_the_offset() {
        let value: DateTime = serde_json::from_str("\"2026-01-02T03:04:05.5+02:00\"").unwrap();
        assert_eq!(isoformat(&value), "2026-01-02T03:04:05.500000+02:00");
    }
}

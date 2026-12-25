//! Device registration (port of `agent/registration.py`, specification
//! sections 4, 14, 15.3). The private key never leaves the device: it signs,
//! and it is written to one file at mode 0600.

use std::fmt;
use std::fs::{self, DirBuilder, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;

use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use ed25519_dalek::{Signer, SigningKey};
use fleet_protocol::registration::encode_bytes;
use fleet_protocol::{
    AgentRegistrationFile, RegistrationAccepted, TokenChallenge, TokenIssued, TokenRequest,
    verification_code_for,
};
use rustix::fs::OFlags;
use serde::de::DeserializeOwned;
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::endpoints::FleetConnection;
use crate::http::{Client, Request, Response, Trust};
use crate::{age_identity, pytext, safe_io};

pub const DEFAULT_REGISTRATION_FILE: &str = "/boot/firmware/agent-registration.json";
pub const DEFAULT_DATA_DIR: &str = "/var/lib/thermoctl-agent";
const PRIVATE_KEY_FILENAME: &str = "device_private_key.pem";
const TOKEN_FILENAME: &str = "agent_token";
const STATUS_FILENAME: &str = "registration_status";
const PENDING_FILENAME: &str = "registration_pending";
const TOKEN_DOMAIN_PREFIX: &[u8] = b"thermoctl-fleet/token/v1\0";

/// PKCS#8 version 1 of an Ed25519 key, up to the 32 bytes of the key itself:
/// what Python writes and reads.
const PKCS8_PREFIX: [u8; 16] = [
    0x30, 0x2e, 0x02, 0x01, 0x00, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x04, 0x22, 0x04, 0x20,
];
const PEM_BEGIN: &str = "-----BEGIN PRIVATE KEY-----";
const PEM_END: &str = "-----END PRIVATE KEY-----";

/// Section 3: ask about once a minute whether the landlord has confirmed.
pub const POLL_INTERVAL_S: f64 = 60.0;
const MIN_RETRY_AFTER_S: f64 = 1.0;
const MAX_RETRY_AFTER_S: f64 = 300.0;

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// The server's `Retry-After`, never taken as it is.
pub fn parse_and_clamp_retry_after(raw: Option<&str>, default: f64) -> f64 {
    let parsed = raw.filter(|text| !text.is_empty()).and_then(pytext::float);
    let mut candidate = parsed.unwrap_or(default);
    if !candidate.is_finite() {
        candidate = default;
    }
    if !candidate.is_finite() {
        candidate = POLL_INTERVAL_S;
    }
    candidate.clamp(MIN_RETRY_AFTER_S, MAX_RETRY_AFTER_S)
}

const TOKEN_RANDOM_LENGTH: usize = 43;

/// The apartment named by `agent_<apartment>_<random>`; only used to build the
/// token rotation URL, never to authenticate anything.
pub fn apartment_id_from_token(token: &str) -> Option<String> {
    let rest = token.strip_prefix("agent_")?;
    let split = rest.len().checked_sub(TOKEN_RANDOM_LENGTH)?;
    let random = rest.get(split..)?;
    let apartment = rest.get(..split)?.strip_suffix('_')?;
    let url_safe = random
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
    (url_safe && !apartment.is_empty()).then(|| apartment.to_owned())
}

const APARTMENT_ID_FILENAME: &str = "apartment_id";

/// Keeps the apartment this device was registered for in its own file.
pub fn pin_apartment_id(data_dir: &Path, token: &str) -> Result<(), RegistrationError> {
    let Some(apartment) = apartment_id_from_token(token) else {
        return Ok(());
    };
    let path = data_dir.join(APARTMENT_ID_FILENAME);
    safe_io::write_bytes_safe(&path, apartment.as_bytes(), 0o600).map_err(failed)
}

/// The apartment this device was registered for, or `None` if `token` names a
/// different one: only a new registration on the device changes the apartment.
/// A device registered before this file existed keeps what its token names now.
pub fn pinned_apartment_id(
    data_dir: &Path,
    token: &str,
) -> Result<Option<String>, RegistrationError> {
    let named = apartment_id_from_token(token);
    let path = data_dir.join(APARTMENT_ID_FILENAME);
    let Some(raw) = safe_io::read_bytes_safe(&path, 1024).map_err(failed)? else {
        pin_apartment_id(data_dir, token)?;
        return Ok(named);
    };
    Ok(named.filter(|named| named.as_bytes() == raw.as_slice()))
}

#[derive(Debug)]
pub struct RegistrationError(pub String);

impl fmt::Display for RegistrationError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for RegistrationError {}

pub(crate) fn failed(error: impl fmt::Display) -> RegistrationError {
    RegistrationError(error.to_string())
}

pub(crate) fn create_private_dir(path: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)
}

/// A new file at mode 0600 from its first byte; never through a symlink and
/// never over an existing file. Complete and on disk when this returns: the
/// one-time code is erased right afterwards.
pub(crate) fn write_private_file(path: &Path, data: &[u8]) -> io::Result<()> {
    let parent = safe_io::parent_of(path);
    create_private_dir(parent)?;
    let temporary = safe_io::temporary_for(path)?;
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .custom_flags(OFlags::NOFOLLOW.bits() as i32)
        .open(&temporary)?;
    let linked = file
        .write_all(data)
        .and_then(|()| file.sync_all())
        // A link, not a rename: it refuses an existing path.
        .and_then(|()| fs::hard_link(&temporary, path));
    drop(file);
    let _ = fs::remove_file(&temporary);
    linked?;
    safe_io::fsync_directory(parent)
}

/// A regular file at mode exactly 0600, checked before and after opening.
pub(crate) fn read_private_file(path: &Path) -> Result<Vec<u8>, RegistrationError> {
    let refuse = |what: String| {
        RegistrationError(format!(
            "{} {what} -- refusing to load it as a private key/token file.",
            path.display()
        ))
    };
    let found = fs::symlink_metadata(path).map_err(failed)?;
    if found.file_type().is_symlink() {
        return Err(refuse("is a symlink".into()));
    }
    if !found.is_file() {
        return Err(refuse("is not a regular file".into()));
    }
    let mode = found.mode() & 0o7777;
    if mode != 0o600 {
        return Err(refuse(format!("has mode 0o{mode:o}, expected 0600")));
    }
    let flags = OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let mut file = OpenOptions::new()
        .read(true)
        .custom_flags(flags.bits() as i32)
        .open(path)
        .map_err(failed)?;
    if !file.metadata().map_err(failed)?.is_file() {
        return Err(refuse("is not a regular file".into()));
    }
    let mut data = Vec::new();
    file.read_to_end(&mut data).map_err(failed)?;
    Ok(data)
}

fn to_pem(key: &SigningKey) -> String {
    let der = [PKCS8_PREFIX.as_slice(), key.as_bytes()].concat();
    format!("{PEM_BEGIN}\n{}\n{PEM_END}\n", STANDARD.encode(der))
}

fn from_pem(pem: &[u8]) -> Option<SigningKey> {
    let text = std::str::from_utf8(pem).ok()?;
    let (_, rest) = text.split_once(PEM_BEGIN)?;
    let (body, _) = rest.split_once(PEM_END)?;
    let body: String = body.chars().filter(|c| !c.is_ascii_whitespace()).collect();
    let der = STANDARD.decode(body).ok()?;
    let secret: [u8; 32] = der.strip_prefix(PKCS8_PREFIX.as_slice())?.try_into().ok()?;
    Some(SigningKey::from_bytes(&secret))
}

/// The device's Ed25519 key, generated once.
pub fn load_or_create_private_key(data_dir: &Path) -> Result<SigningKey, RegistrationError> {
    let path = data_dir.join(PRIVATE_KEY_FILENAME);
    if fs::symlink_metadata(&path).is_ok() {
        return from_pem(&read_private_file(&path)?).ok_or_else(|| {
            RegistrationError(format!(
                "{} does not hold an Ed25519 private key.",
                path.display()
            ))
        });
    }
    let mut secret = [0u8; 32];
    getrandom::fill(&mut secret).map_err(failed)?;
    let key = SigningKey::from_bytes(&secret);
    write_private_file(&path, to_pem(&key).as_bytes()).map_err(failed)?;
    Ok(key)
}

pub fn token_path(data_dir: &Path) -> PathBuf {
    data_dir.join(TOKEN_FILENAME)
}

/// `None` if this device has not completed registration yet.
pub fn load_token(data_dir: &Path) -> Result<Option<String>, RegistrationError> {
    let path = token_path(data_dir);
    if fs::symlink_metadata(&path).is_err() {
        return Ok(None);
    }
    let text = String::from_utf8(read_private_file(&path)?)
        .map_err(|_| RegistrationError("the stored token is not UTF-8".into()))?;
    Ok(Some(pytext::strip(&text).to_owned()))
}

/// Read by the status LEDs and anything else on the device.
fn write_status(
    data_dir: &Path,
    status: &str,
    verification_code: Option<&str>,
) -> Result<(), RegistrationError> {
    let mut text = format!("status={status}\n");
    if let Some(code) = verification_code {
        text.push_str(&format!("verification_code={code}\n"));
    }
    safe_io::write_bytes_safe(&data_dir.join(STATUS_FILENAME), text.as_bytes(), 0o644)
        .map_err(failed)
}

/// The id of a registration already accepted for this very code, so that an
/// interrupted wait goes on instead of spending the one-time code again. Not a
/// secret: the token still needs a signature with the private key.
pub fn load_pending(data_dir: &Path, code_digest: &str) -> Option<String> {
    let text = fs::read_to_string(data_dir.join(PENDING_FILENAME)).ok()?;
    let pending: Value = serde_json::from_str(&text).ok()?;
    if pending.get("code_sha256")?.as_str()? != code_digest {
        return None;
    }
    // Python would `str()` anything here; only a string is ever written.
    pending.get("registration_id")?.as_str().map(str::to_owned)
}

fn save_pending(data_dir: &Path, id: &str, code_digest: &str) -> Result<(), RegistrationError> {
    let text = format!(
        r#"{{"registration_id": {}, "code_sha256": {}}}"#,
        pytext::json_dumps(&Value::from(id)).map_err(failed)?,
        pytext::json_dumps(&Value::from(code_digest)).map_err(failed)?,
    );
    safe_io::write_bytes_safe(&data_dir.join(PENDING_FILENAME), text.as_bytes(), 0o600)
        .map_err(failed)
}

fn remove_pending(data_dir: &Path) -> Result<(), RegistrationError> {
    match fs::remove_file(data_dir.join(PENDING_FILENAME)) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => Err(failed(error)),
        _ => Ok(()),
    }
}

/// The file holds the one-time code, so of a parser's message only what names
/// no value is repeated.
fn parse_registration_file(
    path: &Path,
    text: &str,
) -> Result<AgentRegistrationFile, RegistrationError> {
    serde_json::from_str(text).map_err(|error| {
        let detail = error.to_string();
        let ours = [
            "fleet_address: ",
            "registration_code: ",
            "fallback_fleet_address: ",
            "missing field `",
        ];
        let detail = if ours.iter().any(|start| detail.starts_with(start)) {
            detail
        } else {
            format!("line {} column {}", error.line(), error.column())
        };
        failed(format!(
            "{} is not a valid registration file: {detail}",
            path.display()
        ))
    })
}

/// The defaults are production; the rest are for tests.
pub struct RegisterOptions {
    pub trust: Trust,
    pub poll_interval_s: f64,
    pub max_polls: Option<u32>,
    pub sleep: Box<dyn Fn(f64)>,
}

impl Default for RegisterOptions {
    fn default() -> Self {
        Self {
            trust: Trust::System,
            poll_interval_s: POLL_INTERVAL_S,
            max_polls: None,
            sleep: Box::new(|seconds| {
                std::thread::sleep(Duration::try_from_secs_f64(seconds).unwrap_or_default());
            }),
        }
    }
}

#[derive(Clone)]
pub struct RegistrationOutcome {
    pub token: String,
    pub already_registered: bool,
}

impl fmt::Debug for RegistrationOutcome {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("RegistrationOutcome")
            .field("already_registered", &self.already_registered)
            .finish_non_exhaustive()
    }
}

/// A response that must have this status and fit this model.
pub(crate) fn expect<T: DeserializeOwned>(
    response: &Response,
    status: u16,
    what: &str,
) -> Result<T, RegistrationError> {
    if response.status != status {
        return Err(RegistrationError(format!(
            "{what} was refused: {} {}",
            response.status,
            response.text()
        )));
    }
    serde_json::from_slice(&response.body)
        .map_err(|_| RegistrationError(format!("{what}: unexpected answer from the server")))
}

pub(crate) fn json(model: &impl serde::Serialize) -> Result<String, RegistrationError> {
    serde_json::to_string(model).map_err(failed)
}

fn connect(config: &AgentRegistrationFile, trust: &Trust) -> Result<Client, RegistrationError> {
    let Some(fallback) = &config.fallback_fleet_address else {
        return Client::new(&config.fleet_address, trust.clone()).map_err(failed);
    };
    // Registration is a few single requests: start on the path that answers.
    let connection =
        FleetConnection::from_addresses(&config.fleet_address, Some(fallback), trust.clone())
            .map_err(failed)?;
    connection.select_initial_path();
    Client::following(connection).map_err(failed)
}

/// The whole registration. An existing token means nothing is contacted.
pub fn register(
    registration_file: &Path,
    data_dir: &Path,
    options: &RegisterOptions,
) -> Result<RegistrationOutcome, RegistrationError> {
    create_private_dir(data_dir).map_err(failed)?;
    if let Some(token) = load_token(data_dir)? {
        return Ok(RegistrationOutcome {
            token,
            already_registered: true,
        });
    }
    let text = fs::read_to_string(registration_file)
        .map_err(|error| failed(format!("{}: {error}", registration_file.display())))?;
    let config = parse_registration_file(registration_file, &text)?;
    let private_key = load_or_create_private_key(data_dir)?;
    let public_key = encode_bytes(private_key.verifying_key().as_bytes());
    let identity = age_identity::load_or_create_identity(data_dir).map_err(failed)?;
    let client = connect(&config, &options.trust)?;

    let code_digest = hex(&Sha256::digest(config.registration_code.as_bytes()));
    let id = match load_pending(data_dir, &code_digest) {
        Some(id) => id,
        None => {
            let body = serde_json::json!({
                "registration_code": config.registration_code,
                "public_key": public_key,
                "age_recipient": age_identity::recipient_for(&identity),
            });
            let id = submit_registration(&client, body.to_string())?;
            save_pending(data_dir, &id, &code_digest)?;
            id
        }
    };

    let code = verification_code_for(&public_key).map_err(failed)?;
    info!("Registered, waiting for assignment in the fleet UI. Verification code: {code}");
    write_status(data_dir, "waiting_for_assignment", Some(&code))?;

    let challenge = poll_for_challenge(&client, &id, data_dir, options)?;
    let message = [
        TOKEN_DOMAIN_PREFIX,
        id.as_bytes(),
        b"\0",
        challenge.nonce.as_bytes(),
    ]
    .concat();
    let request = TokenRequest {
        signature: encode_bytes(&private_key.sign(&message).to_bytes()),
        nonce: challenge.nonce,
    };
    let response = client
        .send(Request::post(&format!("/v1/registration/{id}/token")).json(json(&request)?))
        .map_err(failed)?;
    let issued: TokenIssued = expect(&response, 200, "POST .../token")?;

    pin_apartment_id(data_dir, &issued.token)?;
    write_private_file(&token_path(data_dir), issued.token.as_bytes()).map_err(failed)?;
    remove_pending(data_dir)?;
    write_status(data_dir, "assigned", None)?;
    info!("Registration complete, agent token stored.");
    Ok(RegistrationOutcome {
        token: issued.token,
        already_registered: false,
    })
}

fn submit_registration(client: &Client, body: String) -> Result<String, RegistrationError> {
    let response = client
        .send(Request::post("/v1/registration").json(body))
        .map_err(failed)?;
    // No body in the message: a validation error echoes the request, and with
    // it the one-time code, into the journal.
    if response.status != 201 {
        return Err(RegistrationError(format!(
            "POST /v1/registration was refused: {}",
            response.status
        )));
    }
    let accepted: RegistrationAccepted = expect(&response, 201, "POST /v1/registration")?;
    Ok(accepted.registration_id)
}

fn poll_for_challenge(
    client: &Client,
    registration_id: &str,
    data_dir: &Path,
    options: &RegisterOptions,
) -> Result<TokenChallenge, RegistrationError> {
    let mut polls = 0;
    let path = format!("/v1/registration/{registration_id}/challenge");
    loop {
        let response = client.send(Request::post(&path)).map_err(failed)?;
        // Fleet does not know the remembered registration: start over next time.
        if response.status == 404 {
            remove_pending(data_dir)?;
            return Err(RegistrationError(
                "POST .../challenge was refused: 404".into(),
            ));
        }
        if response.status != 202 {
            return expect(&response, 200, "POST .../challenge");
        }
        polls += 1;
        if options.max_polls.is_some_and(|max| polls >= max) {
            return Err(RegistrationError(format!(
                "Timed out waiting for the fleet UI to confirm this device (after {polls} poll(s))."
            )));
        }
        (options.sleep)(parse_and_clamp_retry_after(
            response.header("Retry-After"),
            options.poll_interval_s,
        ));
    }
}

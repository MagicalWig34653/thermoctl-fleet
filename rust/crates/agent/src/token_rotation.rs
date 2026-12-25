//! A new token after a tenant change (port of `agent/token_rotation.py`,
//! specification section 12). The device key is loaded, never replaced.

use std::fs;
use std::path::Path;

use ed25519_dalek::Signer;
use fleet_protocol::registration::encode_bytes;
use fleet_protocol::{TokenChallenge, TokenIssued, TokenRequest};
use serde::de::DeserializeOwned;

use crate::http::{Client, Request, Response};
use crate::registration::apartment_id_from_token;
use crate::registration::{
    RegistrationError, expect, failed, json, load_or_create_private_key, token_path,
};
use crate::safe_io;

const DOMAIN_PREFIX: &[u8] = b"thermoctl-fleet/token-rotation/v1\0";

#[derive(Debug)]
pub enum RotationError {
    /// Fleet said no; only this counts towards the backoff.
    Refused(String),
    /// The flow did not get that far, or its answer was unusable.
    Failed(RegistrationError),
}

impl From<RegistrationError> for RotationError {
    fn from(error: RegistrationError) -> Self {
        Self::Failed(error)
    }
}

fn accepted<T: DeserializeOwned>(response: &Response, what: &str) -> Result<T, RotationError> {
    expect(response, 200, what).map_err(|error| {
        if response.status == 200 {
            RotationError::Failed(error)
        } else {
            RotationError::Refused(error.to_string())
        }
    })
}

/// Atomic and on disk when it returns; a symlink planted at this path is
/// removed, never followed.
fn overwrite_token_file(path: &Path, token: &str) -> Result<(), RegistrationError> {
    if fs::symlink_metadata(path).is_ok_and(|found| found.is_symlink()) {
        fs::remove_file(path).map_err(failed)?;
    }
    safe_io::write_bytes_safe(path, token.as_bytes(), 0o600).map_err(failed)
}

/// Runs the flow once; both requests carry the old token. Returns and stores
/// the new one.
pub fn reauthenticate(
    apartment_id: &str,
    data_dir: &Path,
    client: &Client,
    old_token: &str,
) -> Result<String, RotationError> {
    let private_key = load_or_create_private_key(data_dir)?;
    let authorization = format!("Bearer {old_token}");
    let base = format!("/v1/apartments/{apartment_id}/token-rotation");

    let response = client
        .send(Request::post(&format!("{base}/challenge")).header("Authorization", &authorization))
        .map_err(failed)?;
    let challenge: TokenChallenge = accepted(&response, "POST .../token-rotation/challenge")?;
    let message = [
        DOMAIN_PREFIX,
        apartment_id.as_bytes(),
        b"\0",
        challenge.nonce.as_bytes(),
    ]
    .concat();
    let request = TokenRequest {
        signature: encode_bytes(&private_key.sign(&message).to_bytes()),
        nonce: challenge.nonce,
    };
    let response = client
        .send(
            Request::post(&format!("{base}/token"))
                .header("Authorization", &authorization)
                .json(json(&request)?),
        )
        .map_err(failed)?;
    let issued: TokenIssued = accepted(&response, "POST .../token-rotation/token")?;
    if apartment_id_from_token(&issued.token).is_some_and(|named| named != apartment_id) {
        return Err(RotationError::Failed(failed(
            "The new token names a different apartment.",
        )));
    }
    overwrite_token_file(&token_path(data_dir), &issued.token)?;
    Ok(issued.token)
}

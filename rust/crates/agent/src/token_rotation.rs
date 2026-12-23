//! A new token after a tenant change (port of `agent/token_rotation.py`,
//! specification section 12). The device key is loaded, never replaced.

use std::fs;
use std::path::Path;

use ed25519_dalek::Signer;
use fleet_protocol::registration::encode_bytes;
use fleet_protocol::{TokenChallenge, TokenIssued, TokenRequest};

use crate::http::{Client, Request};
use crate::registration::{
    RegistrationError, expect, failed, json, load_or_create_private_key, token_path,
    write_private_file,
};

const DOMAIN_PREFIX: &[u8] = b"thermoctl-fleet/token-rotation/v1\0";

/// Removed first, then written anew: a moment without a token is better than
/// writing through whatever is there.
fn overwrite_token_file(path: &Path, token: &str) -> Result<(), RegistrationError> {
    if fs::symlink_metadata(path).is_ok() {
        fs::remove_file(path).map_err(failed)?;
    }
    write_private_file(path, token.as_bytes()).map_err(failed)
}

/// Runs the flow once; both requests carry the old token. Returns and stores
/// the new one.
pub fn reauthenticate(
    apartment_id: &str,
    data_dir: &Path,
    client: &Client,
    old_token: &str,
) -> Result<String, RegistrationError> {
    let private_key = load_or_create_private_key(data_dir)?;
    let authorization = format!("Bearer {old_token}");
    let base = format!("/v1/apartments/{apartment_id}/token-rotation");

    let response = client
        .send(Request::post(&format!("{base}/challenge")).header("Authorization", &authorization))
        .map_err(failed)?;
    let challenge: TokenChallenge = expect(&response, 200, "POST .../token-rotation/challenge")?;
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
    let issued: TokenIssued = expect(&response, 200, "POST .../token-rotation/token")?;
    overwrite_token_file(&token_path(data_dir), &issued.token)?;
    Ok(issued.token)
}

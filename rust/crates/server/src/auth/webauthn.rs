//! Passkeys through `webauthn-rs-core`, over what the Python service stores:
//! the raw challenge, the COSE public key and the signature counter. The
//! crate does the protocol and the signature checks; this module only hands
//! it the stored values and adds the refusals `py_webauthn` makes on top.
//! Ed25519 keys, which the crate does not know, go to [`super::passkey_ed25519`].

use std::time::Duration;

use fleet_protocol::registration::encode_bytes;
use serde_json::{Value, json};
use url::Url;
use webauthn_rs_core::WebauthnCore;
use webauthn_rs_core::internals::AuthenticatorData;
use webauthn_rs_core::proto::{
    AttestationFormat, AuthenticationState, COSEAlgorithm, COSEKey, Credential, ParsedAttestation,
    RegisteredExtensions, RegistrationState, UserVerificationPolicy,
};
use webauthn_rs_proto::{PublicKeyCredential, RegisterPublicKeyCredential};

use super::passkey_ed25519 as ed25519;

/// What `py_webauthn` offers by default, in its order.
const ALGORITHMS: [COSEAlgorithm; 4] = [
    COSEAlgorithm::ES384,
    COSEAlgorithm::EDDSA,
    COSEAlgorithm::ES256,
    COSEAlgorithm::RS256,
];
const TIMEOUT: Duration = Duration::from_secs(60);

/// This installation as browsers see it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RelyingParty {
    pub origin: String,
    pub id: String,
    pub name: String,
}

/// A verified new passkey.
pub struct Registered {
    pub id: Vec<u8>,
    pub public_key: Vec<u8>,
    pub sign_count: u32,
}

/// Address of the service and the passkey domain it stands for
/// (`fleet.server_settings.passkey_values`): `("", "")` for no usable URL.
pub fn origin_of(public_url: &str) -> (String, String) {
    let none = || (String::new(), String::new());
    let Some((scheme, rest)) = public_url.split_once("://") else {
        return none();
    };
    let scheme = scheme.to_ascii_lowercase();
    let netloc = rest.split(['/', '?', '#']).next().unwrap_or_default();
    let netloc = netloc.rsplit_once('@').map_or(netloc, |(_, host)| host);
    let (host, port) = match netloc.strip_prefix('[') {
        Some(inside) => match inside.split_once(']') {
            Some((host, after)) => (host, after.strip_prefix(':')),
            None => return none(),
        },
        None => match netloc.split_once(':') {
            Some((host, port)) => (host, Some(port)),
            None => (netloc, None),
        },
    };
    let port = match port.filter(|p| !p.is_empty()) {
        None => None,
        Some(text) if text.bytes().all(|b| b.is_ascii_digit()) => match text.parse::<u16>() {
            Ok(port) => Some(port),
            Err(_) => return none(),
        },
        Some(_) => return none(),
    };
    let host = host.to_lowercase();
    if host.is_empty() {
        return none();
    }
    let shown = if host.contains(':') {
        format!("[{host}]")
    } else {
        host.clone()
    };
    let default = match scheme.as_str() {
        "http" => Some(80),
        "https" => Some(443),
        _ => None,
    };
    let suffix = port
        .filter(|&p| p != 0 && Some(p) != default)
        .map_or_else(String::new, |p| format!(":{p}"));
    (format!("{scheme}://{shown}{suffix}"), host)
}

pub fn registration_options(
    party: &RelyingParty,
    user_id: i64,
    username: &str,
    challenge: &[u8],
) -> Value {
    json!({
        "rp": {"name": party.name, "id": party.id},
        "user": {
            "id": encode_bytes(user_id.to_string().as_bytes()),
            "name": username,
            "displayName": username,
        },
        "challenge": encode_bytes(challenge),
        "pubKeyCredParams": ALGORITHMS
            .iter()
            .map(|&alg| json!({"type": "public-key", "alg": alg as i32}))
            .collect::<Vec<_>>(),
        "timeout": 60000,
        "excludeCredentials": [],
        "authenticatorSelection": {
            "residentKey": "required",
            "requireResidentKey": true,
            "userVerification": "required",
        },
        "attestation": "none",
    })
}

pub fn authentication_options(
    party: &RelyingParty,
    allowed: &[Vec<u8>],
    challenge: &[u8],
) -> Value {
    json!({
        "challenge": encode_bytes(challenge),
        "timeout": 60000,
        "rpId": party.id,
        "allowCredentials": allowed
            .iter()
            .map(|id| json!({"type": "public-key", "id": encode_bytes(id)}))
            .collect::<Vec<_>>(),
        "userVerification": "required",
    })
}

fn core(party: &RelyingParty) -> Option<WebauthnCore> {
    // "Experts only" because the caller has to keep challenges single-use
    // and counters stored, which `consume_challenge` and the store do.
    Some(WebauthnCore::new_unsafe_experts_only(
        &party.name,
        &party.id,
        vec![Url::parse(&party.origin).ok()?],
        TIMEOUT,
        Some(false),
        Some(false),
    ))
}

/// The browser states its origin as text; only the configured one counts,
/// not another spelling of the same URL, and only outside a foreign frame.
fn same_origin(party: &RelyingParty, client_data: &[u8]) -> bool {
    serde_json::from_slice::<Value>(client_data).is_ok_and(|data| {
        data["origin"].as_str() == Some(party.origin.as_str())
            && data["crossOrigin"].as_bool() != Some(true)
    })
}

pub fn verify_registration(
    party: &RelyingParty,
    challenge: &[u8],
    credential_json: &str,
) -> Option<Registered> {
    let response: RegisterPublicKeyCredential = serde_json::from_str(credential_json).ok()?;
    let raw_id: &[u8] = response.raw_id.as_ref();
    if response.type_ != "public-key"
        || response.id != encode_bytes(raw_id)
        || !same_origin(party, response.response.client_data_json.as_ref())
    {
        return None;
    }
    let attestation: &[u8] = response.response.attestation_object.as_ref();
    let new_key = cose_key(attestation)?;
    if let Some(key) = ed25519::public_key(&new_key) {
        let client_data = response.response.client_data_json.as_ref();
        return ed25519::verify_registration(party, challenge, client_data, attestation, &key);
    }
    let state: RegistrationState = serde_json::from_value(json!({
        "policy": UserVerificationPolicy::Required,
        "exclude_credentials": [],
        "challenge": encode_bytes(challenge),
        "credential_algorithms": ALGORITHMS,
        "require_resident_key": true,
        "authenticator_attachment": null,
        "extensions": {},
        "allow_synchronised_authenticators": true,
    }))
    .ok()?;
    let credential = core(party)?
        .register_credential(&response, &state, None)
        .ok()?;
    let id: &[u8] = credential.cred_id.as_ref();
    Some(Registered {
        id: id.to_vec(),
        public_key: serde_cbor_2::to_vec(&new_key).ok()?,
        sign_count: credential.counter,
    })
}

/// The COSE key an attestation object carries, not verified yet. `None` also
/// for a statement in an object that says it has none.
fn cose_key(attestation_object: &[u8]) -> Option<serde_cbor_2::Value> {
    use serde_cbor_2::Value as Cbor;

    let Cbor::Map(map) = serde_cbor_2::from_slice(attestation_object).ok()? else {
        return None;
    };
    let field = |name: &str| map.get(&Cbor::Text(name.to_owned()));
    let empty = matches!(field("attStmt"), Some(Cbor::Map(statement)) if statement.is_empty());
    if matches!(field("fmt"), Some(Cbor::Text(format)) if format == "none") && !empty {
        return None;
    }
    let Some(Cbor::Bytes(bytes)) = field("authData") else {
        return None;
    };
    let data =
        AuthenticatorData::<webauthn_rs_core::proto::Registration>::try_from(bytes.as_slice())
            .ok()?;
    Some(data.acd?.credential_pk)
}

/// The signature counter an assertion presents, before anything is verified:
/// a counter that went back is reported as a copied authenticator.
pub fn presented_count(assertion_json: &str) -> Option<u32> {
    Some(assertion_data(assertion_json)?.counter)
}

fn assertion_data(
    assertion_json: &str,
) -> Option<AuthenticatorData<webauthn_rs_core::proto::Authentication>> {
    let value: Value = serde_json::from_str(assertion_json).ok()?;
    let bytes = lenient_base64(value["response"]["authenticatorData"].as_str()?)?;
    AuthenticatorData::try_from(bytes.as_slice()).ok()
}

fn lenient_base64(text: &str) -> Option<Vec<u8>> {
    fleet_protocol::registration::decode_bytes(text.trim_end_matches('=')).ok()
}

/// Which credential an assertion names.
pub fn credential_id(assertion_json: &str) -> Option<Vec<u8>> {
    let value: Value = serde_json::from_str(assertion_json).ok()?;
    lenient_base64(value["rawId"].as_str()?)
}

/// The account number the authenticator stored with the passkey.
pub fn user_handle(assertion_json: &str) -> Option<Vec<u8>> {
    let value: Value = serde_json::from_str(assertion_json).ok()?;
    lenient_base64(value["response"]["userHandle"].as_str()?)
}

/// The new signature counter, if the assertion answers `challenge` for this
/// installation with user verification and the stored key.
pub fn verify_assertion(
    party: &RelyingParty,
    challenge: &[u8],
    public_key: &[u8],
    stored_count: u32,
    assertion_json: &str,
) -> Option<u32> {
    let response: PublicKeyCredential = serde_json::from_str(assertion_json).ok()?;
    let raw_id: &[u8] = response.raw_id.as_ref();
    if response.type_ != "public-key"
        || response.id != encode_bytes(raw_id)
        || !same_origin(party, response.response.client_data_json.as_ref())
    {
        return None;
    }
    let flags = assertion_data(assertion_json)?;
    let key: serde_cbor_2::Value = serde_cbor_2::from_slice(public_key).ok()?;
    if let Some(key) = ed25519::public_key(&key) {
        return ed25519::verify_assertion(party, challenge, &response.response, stored_count, &key);
    }
    let credential = Credential {
        cred_id: response.raw_id.clone(),
        cred: COSEKey::try_from(&key).ok()?,
        counter: stored_count,
        transports: None,
        user_verified: true,
        // Python neither stores nor compares these two.
        backup_eligible: flags.backup_eligible,
        backup_state: flags.backup_state,
        registration_policy: UserVerificationPolicy::Required,
        extensions: RegisteredExtensions::default(),
        attestation: ParsedAttestation::default(),
        attestation_format: AttestationFormat::None,
    };
    let state: AuthenticationState = serde_json::from_value(json!({
        "credentials": [],
        "policy": UserVerificationPolicy::Required,
        "challenge": encode_bytes(challenge),
        "appid": null,
        "allow_backup_eligible_upgrade": false,
    }))
    .ok()?;
    let result = core(party)?
        .authenticate_single_credential(&response, &state, &credential)
        .ok()?;
    result.user_verified().then(|| result.counter())
}

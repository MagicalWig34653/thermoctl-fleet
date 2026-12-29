//! Passkeys with an Ed25519 key. `webauthn-rs-core` has no Ed25519, but
//! security keys choose it from what the service offers, and `py_webauthn`
//! has stored such keys. The steps are those of the WebAuthn specification
//! (7.1 and 7.2); parsing the authenticator data stays with the crate, the
//! signature check with `ed25519-dalek`.

use fleet_protocol::registration::decode_bytes;
use serde_cbor_2::Value as Cbor;
use serde_json::Value;
use sha2::{Digest, Sha256};
use webauthn_rs_core::internals::AuthenticatorData;
use webauthn_rs_core::proto::{Authentication, Ceremony, Registration};
use webauthn_rs_proto::AuthenticatorAssertionResponseRaw;

use super::webauthn::{Registered, RelyingParty};
use crate::crypto::verify_signature;

/// COSE numbers (RFC 9053).
const KEY_TYPE_OKP: i128 = 1;
const ALGORITHM_EDDSA: i128 = -8;
const CURVE_ED25519: i128 = 6;

/// The key, if this COSE key is an Ed25519 one.
pub(super) fn public_key(key: &Cbor) -> Option<[u8; 32]> {
    let Cbor::Map(map) = key else { return None };
    let is = |label: i128, value: i128| matches!(map.get(&Cbor::Integer(label)), Some(Cbor::Integer(v)) if *v == value);
    if !(is(1, KEY_TYPE_OKP) && is(3, ALGORITHM_EDDSA) && is(-1, CURVE_ED25519)) {
        return None;
    }
    match map.get(&Cbor::Integer(-2)) {
        Some(Cbor::Bytes(x)) => x.as_slice().try_into().ok(),
        _ => None,
    }
}

/// The browser's part: the ceremony, the challenge and the page.
fn client_data_holds(
    party: &RelyingParty,
    challenge: &[u8],
    kind: &str,
    client_data: &[u8],
) -> bool {
    let Ok(data) = serde_json::from_slice::<Value>(client_data) else {
        return false;
    };
    let answered = data["challenge"]
        .as_str()
        .and_then(|text| decode_bytes(text).ok());
    data["type"].as_str() == Some(kind)
        && answered.as_deref() == Some(challenge)
        && data["origin"].as_str() == Some(party.origin.as_str())
        && data["crossOrigin"].as_bool() != Some(true)
}

/// The authenticator's part: this installation, a person present and verified.
fn authenticator_data<T: Ceremony>(
    party: &RelyingParty,
    raw: &[u8],
) -> Option<AuthenticatorData<T>> {
    let data = AuthenticatorData::<T>::try_from(raw).ok()?;
    let this_installation = raw.get(..32)? == Sha256::digest(party.id.as_bytes()).as_slice();
    let flags_hold =
        data.user_present && data.user_verified && (data.backup_eligible || !data.backup_state);
    (this_installation && flags_hold).then_some(data)
}

fn signed(key: &[u8; 32], signature: &[u8], authenticator_data: &[u8], client_data: &[u8]) -> bool {
    let message = [authenticator_data, Sha256::digest(client_data).as_slice()].concat();
    verify_signature(key, signature, &message)
}

/// The service asks for no attestation. A statement is therefore empty or
/// made with the new key itself; certificates are not accepted.
fn statement_holds(
    format: &Cbor,
    statement: &Cbor,
    key: &[u8; 32],
    authenticator_data: &[u8],
    client_data: &[u8],
) -> bool {
    let (Cbor::Text(format), Cbor::Map(statement)) = (format, statement) else {
        return false;
    };
    let field = |name: &str| statement.get(&Cbor::Text(name.to_owned()));
    match format.as_str() {
        "none" => statement.is_empty(),
        "packed" => match (field("alg"), field("sig"), field("x5c")) {
            (Some(Cbor::Integer(ALGORITHM_EDDSA)), Some(Cbor::Bytes(signature)), None) => {
                signed(key, signature, authenticator_data, client_data)
            }
            _ => false,
        },
        _ => false,
    }
}

pub(super) fn verify_registration(
    party: &RelyingParty,
    challenge: &[u8],
    client_data: &[u8],
    attestation_object: &[u8],
    key: &[u8; 32],
) -> Option<Registered> {
    let Cbor::Map(map) = serde_cbor_2::from_slice(attestation_object).ok()? else {
        return None;
    };
    let field = |name: &str| map.get(&Cbor::Text(name.to_owned()));
    let Some(Cbor::Bytes(raw)) = field("authData") else {
        return None;
    };
    let data = authenticator_data::<Registration>(party, raw)?;
    let credential = data.acd?;
    // A weak key would verify signatures nobody made.
    let holds = client_data_holds(party, challenge, "webauthn.create", client_data)
        && public_key(&credential.credential_pk).as_ref() == Some(key)
        && crate::crypto::public_key_is_acceptable(key)
        && !credential.credential_id.is_empty()
        && statement_holds(field("fmt")?, field("attStmt")?, key, raw, client_data);
    if !holds {
        return None;
    }
    Some(Registered {
        public_key: serde_cbor_2::to_vec(&credential.credential_pk).ok()?,
        id: credential.credential_id,
        sign_count: data.counter,
    })
}

/// The new signature counter of a good assertion.
pub(super) fn verify_assertion(
    party: &RelyingParty,
    challenge: &[u8],
    response: &AuthenticatorAssertionResponseRaw,
    stored_count: u32,
    key: &[u8; 32],
) -> Option<u32> {
    let raw: &[u8] = response.authenticator_data.as_ref();
    let client_data: &[u8] = response.client_data_json.as_ref();
    let data = authenticator_data::<Authentication>(party, raw)?;
    let counts_on = (data.counter == 0 && stored_count == 0) || data.counter > stored_count;
    let holds = client_data_holds(party, challenge, "webauthn.get", client_data)
        && counts_on
        && signed(key, response.signature.as_ref(), raw, client_data);
    holds.then_some(data.counter)
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use ed25519_dalek::{Signer, SigningKey};
    use fleet_protocol::registration::encode_bytes;
    use serde_json::json;

    use super::*;

    const CHALLENGE: &[u8] = b"a challenge";

    fn party() -> RelyingParty {
        RelyingParty {
            origin: "https://fleet.test".to_owned(),
            id: "fleet.test".to_owned(),
            name: "fleet".to_owned(),
        }
    }

    fn cose(entries: &[(i128, Cbor)]) -> Cbor {
        Cbor::Map(
            entries
                .iter()
                .map(|(label, value)| (Cbor::Integer(*label), value.clone()))
                .collect::<BTreeMap<_, _>>(),
        )
    }

    fn assertion(
        signer: &SigningKey,
        flags: u8,
        counter: u32,
    ) -> AuthenticatorAssertionResponseRaw {
        let client_data = json!({
            "type": "webauthn.get",
            "challenge": encode_bytes(CHALLENGE),
            "origin": "https://fleet.test",
        })
        .to_string()
        .into_bytes();
        let mut data = Sha256::digest(b"fleet.test").to_vec();
        data.push(flags);
        data.extend(counter.to_be_bytes());
        let message = [data.as_slice(), Sha256::digest(&client_data).as_slice()].concat();
        AuthenticatorAssertionResponseRaw {
            authenticator_data: data,
            client_data_json: client_data,
            signature: signer.sign(&message).to_bytes().to_vec(),
            user_handle: None,
        }
    }

    #[test]
    fn only_a_whole_ed25519_key_is_one() {
        let good = [
            (1, Cbor::Integer(1)),
            (3, Cbor::Integer(-8)),
            (-1, Cbor::Integer(6)),
            (-2, Cbor::Bytes(vec![7; 32])),
        ];
        assert_eq!(public_key(&cose(&good)), Some([7; 32]));
        for (position, value) in [
            (0, Cbor::Integer(2)),
            (1, Cbor::Integer(-7)),
            (2, Cbor::Integer(7)),
            (3, Cbor::Bytes(vec![7; 31])),
        ] {
            let mut bad = good.clone();
            bad[position].1 = value;
            assert_eq!(public_key(&cose(&bad)), None, "{position}");
            assert_eq!(
                public_key(&cose(&[&good[..position], &good[position + 1..]].concat())),
                None
            );
        }
        assert_eq!(public_key(&Cbor::Null), None);
    }

    #[test]
    fn an_assertion_counts_only_with_its_key_challenge_and_a_new_counter() {
        let signer = SigningKey::from_bytes(&[9; 32]);
        let key = signer.verifying_key().to_bytes();
        let good = assertion(&signer, 0x05, 4);
        let check = |challenge: &[u8], stored, key: &[u8; 32]| {
            verify_assertion(&party(), challenge, &good, stored, key)
        };
        assert_eq!(check(CHALLENGE, 3, &key), Some(4));
        assert_eq!(check(CHALLENGE, 4, &key), None);
        assert_eq!(check(b"another", 3, &key), None);
        let other = SigningKey::from_bytes(&[8; 32]).verifying_key().to_bytes();
        assert_eq!(check(CHALLENGE, 3, &other), None);
        for flags in [0x00, 0x01, 0x04, 0x15] {
            let bad = assertion(&signer, flags, 4);
            assert_eq!(
                verify_assertion(&party(), CHALLENGE, &bad, 3, &key),
                None,
                "{flags}"
            );
        }
    }

    #[test]
    fn a_key_of_small_order_is_never_registered() {
        // The neutral element: it "verifies" signatures nobody made.
        let mut weak = [0; 32];
        weak[0] = 1;
        assert!(!crate::crypto::public_key_is_acceptable(&weak));
        assert!(!signed(&weak, &[0; 64], b"", b""));
    }
}

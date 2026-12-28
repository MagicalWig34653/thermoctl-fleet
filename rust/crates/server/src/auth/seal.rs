//! AES-256-GCM for stored secrets (`fleet/totp_crypto.py`): nonce and
//! ciphertext in base64, bound to their use by the associated data.

use aes_gcm::aead::{Aead, KeyInit, Payload};
use aes_gcm::{Aes256Gcm, Nonce};
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE;
use fleet_protocol::registration::decode_bytes;

use crate::crypto;
use crate::settings::{Env, SettingsError, TOTP_KEY_ENV, TOTP_KEY_PREVIOUS_ENV, load_key};

/// Seals with the current key and a fresh nonce.
pub fn seal(env: &Env, context: &[u8], secret: &str) -> Result<String, SettingsError> {
    let key = load_key(env, TOTP_KEY_ENV)?;
    let failed = || SettingsError("a secret could not be encrypted".to_owned());
    let nonce = crypto::random_bytes::<12>().map_err(|_| failed())?;
    let payload = Payload {
        msg: secret.as_bytes(),
        aad: context,
    };
    let ciphertext = Aes256Gcm::new(&key.into())
        .encrypt(&Nonce::from(nonce), payload)
        .map_err(|_| failed())?;
    Ok(URL_SAFE.encode([nonce.as_slice(), &ciphertext].concat()))
}

/// Opens with the current key or, during a rotation, the previous one.
/// `None` for anything that was not sealed for this use.
pub fn open(env: &Env, context: &[u8], blob: &str) -> Option<String> {
    let raw = decode_bytes(blob).ok()?;
    if raw.len() <= 12 {
        return None;
    }
    let (nonce, ciphertext) = raw.split_at(12);
    let nonce: [u8; 12] = nonce.try_into().ok()?;
    let mut keys = vec![load_key(env, TOTP_KEY_ENV).ok()?];
    if env.non_empty(TOTP_KEY_PREVIOUS_ENV).is_some() {
        keys.push(load_key(env, TOTP_KEY_PREVIOUS_ENV).ok()?);
    }
    keys.into_iter().find_map(|key| {
        let payload = Payload {
            msg: ciphertext,
            aad: context,
        };
        let plain = Aes256Gcm::new(&key.into())
            .decrypt(&Nonce::from(nonce), payload)
            .ok()?;
        String::from_utf8(plain).ok()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const KEY: &str = "ERERERERERERERERERERERERERERERERERERERERERE=";
    const OTHER: &str = "IiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiI=";

    #[test]
    fn what_was_sealed_opens_only_for_the_same_use() {
        let env = Env::from_pairs([(TOTP_KEY_ENV, KEY)]);
        let blob = seal(&env, b"7", "a secret").unwrap();
        assert_eq!(open(&env, b"7", &blob).as_deref(), Some("a secret"));
        assert_eq!(open(&env, b"8", &blob), None);
        assert_ne!(blob, seal(&env, b"7", "a secret").unwrap());
        assert!(!blob.contains("secret"));
    }

    #[test]
    fn a_changed_or_short_value_does_not_open() {
        let env = Env::from_pairs([(TOTP_KEY_ENV, KEY)]);
        let blob = seal(&env, b"7", "a secret").unwrap();
        let mut bytes = decode_bytes(&blob).unwrap();
        *bytes.last_mut().unwrap() ^= 1;
        let changed = fleet_protocol::registration::encode_bytes(&bytes);
        for blob in [changed.as_str(), "", "AAAA", "not base64 !"] {
            assert_eq!(open(&env, b"7", blob), None, "{blob}");
        }
    }

    #[test]
    fn the_previous_key_reads_but_never_writes() {
        let old = Env::from_pairs([(TOTP_KEY_ENV, KEY)]);
        let both = Env::from_pairs([(TOTP_KEY_ENV, OTHER), (TOTP_KEY_PREVIOUS_ENV, KEY)]);
        let new = Env::from_pairs([(TOTP_KEY_ENV, OTHER)]);
        let blob = seal(&old, b"7", "a secret").unwrap();
        assert_eq!(open(&both, b"7", &blob).as_deref(), Some("a secret"));
        assert_eq!(open(&new, b"7", &blob), None);
        let written = seal(&both, b"7", "a secret").unwrap();
        assert_eq!(open(&new, b"7", &written).as_deref(), Some("a secret"));
    }

    #[test]
    fn without_a_key_nothing_is_sealed_or_opened() {
        assert!(seal(&Env::default(), b"7", "x").is_err());
        assert_eq!(open(&Env::default(), b"7", "AAAA"), None);
    }
}

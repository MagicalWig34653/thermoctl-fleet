//! Tokens, random values, the Ed25519 checks of `fleet/ed25519_checks.py`
//! and the age recipient check of `fleet/age_key_block.py`.

use ed25519_dalek::{Signature, Verifier, VerifyingKey};
use sha2::{Digest, Sha256};

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// SHA-256 hex digest of a token. Tokens carry at least 32 random bytes, so
/// an unsalted fast hash is right for them (never for passwords).
pub fn hash_token(token: &str) -> String {
    hex(&Sha256::digest(token.as_bytes()))
}

/// Fails only when the operating system cannot deliver randomness; callers
/// must then refuse the request.
pub fn random_bytes<const N: usize>() -> Result<[u8; N], getrandom::Error> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes)?;
    Ok(bytes)
}

/// `secrets.token_urlsafe(n)`.
pub fn token_urlsafe<const N: usize>() -> Result<String, getrandom::Error> {
    Ok(fleet_protocol::registration::encode_bytes(&random_bytes::<
        N,
    >()?))
}

/// The group order L, little endian.
const GROUP_ORDER: [u8; 32] = [
    0xed, 0xd3, 0xf5, 0x5c, 0x1a, 0x63, 0x12, 0x58, 0xd6, 0x9c, 0xf7, 0xa2, 0xde, 0xf9, 0xde, 0x14,
    0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x10,
];

/// Little-endian `a < b`.
fn less_than(a: &[u8; 32], b: &[u8; 32]) -> bool {
    for i in (0..32).rev() {
        if a[i] != b[i] {
            return a[i] < b[i];
        }
    }
    false
}

/// A canonically encoded point outside the small subgroup, or `None`.
fn strong_point(raw: &[u8]) -> Option<VerifyingKey> {
    let bytes: [u8; 32] = raw.try_into().ok()?;
    // y must be below p = 2^255 - 19. The one other non-canonical form, x = 0
    // with the sign bit set, only exists for small-order points.
    let mut p = [0xff; 32];
    p[0] = 0xed;
    p[31] = 0x7f;
    let mut y = bytes;
    y[31] &= 0x7f;
    if !less_than(&y, &p) {
        return None;
    }
    let key = VerifyingKey::from_bytes(&bytes).ok()?;
    (!key.is_weak()).then_some(key)
}

pub fn public_key_is_acceptable(raw: &[u8]) -> bool {
    strong_point(raw).is_some()
}

/// Verifies with the same refusals as the Python side: weak or non-canonical
/// key and `R`, and `S` not below the group order.
pub fn verify_signature(public_key: &[u8], signature: &[u8], message: &[u8]) -> bool {
    let Some(key) = strong_point(public_key) else {
        return false;
    };
    let Ok(raw): Result<[u8; 64], _> = signature.try_into() else {
        return false;
    };
    let (mut r, mut s) = ([0; 32], [0; 32]);
    r.copy_from_slice(&raw[..32]);
    s.copy_from_slice(&raw[32..]);
    if strong_point(&r).is_none() || !less_than(&s, &GROUP_ORDER) {
        return false;
    }
    key.verify(message, &Signature::from_bytes(&raw)).is_ok()
}

/// An age X25519 public recipient: bech32 with the prefix `age` over 32 bytes.
pub fn is_age_recipient(recipient: &str) -> bool {
    if recipient.contains("AGE-SECRET-KEY-") {
        return false;
    }
    let text = recipient.trim();
    let mixed = text.bytes().any(|b| b.is_ascii_lowercase())
        && text.bytes().any(|b| b.is_ascii_uppercase());
    if mixed || !text.is_ascii() {
        return false;
    }
    let lower = text.to_ascii_lowercase();
    let Some((prefix, data)) = lower.rsplit_once('1') else {
        return false;
    };
    // 32 bytes are 52 characters, then 6 of checksum.
    if prefix != "age" || data.len() != 58 {
        return false;
    }
    const CHARSET: &[u8] = b"qpzry9x8gf2tvdw0s3jn54khce6mua7l";
    let mut values = Vec::with_capacity(data.len());
    for c in data.bytes() {
        match CHARSET.iter().position(|&x| x == c) {
            Some(value) => values.push(value as u32),
            None => return false,
        }
    }
    let expanded = prefix
        .bytes()
        .map(|b| u32::from(b >> 5))
        .chain([0])
        .chain(prefix.bytes().map(|b| u32::from(b & 31)));
    let mut checksum: u32 = 1;
    for value in expanded.chain(values.iter().copied()) {
        let top = checksum >> 25;
        checksum = ((checksum & 0x01ff_ffff) << 5) ^ value;
        for (i, generator) in [
            0x3b6a_57b2,
            0x2650_8e6d,
            0x1ea1_19fa,
            0x3d42_33dd,
            0x2a14_62b3,
        ]
        .into_iter()
        .enumerate()
        {
            if (top >> i) & 1 == 1 {
                checksum ^= generator;
            }
        }
    }
    // The last of the 52 characters carries 1 data bit and 4 zero bits.
    checksum == 1 && values[51] & 0x0f == 0
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signer, SigningKey};

    #[test]
    fn a_genuine_signature_verifies_and_a_forged_one_does_not() {
        let key = SigningKey::from_bytes(&[7; 32]);
        let public = key.verifying_key().to_bytes();
        let mut signature = key.sign(b"message").to_bytes();
        assert!(verify_signature(&public, &signature, b"message"));
        assert!(!verify_signature(&public, &signature, b"other"));
        // S + L verifies in a naive implementation.
        let mut carry = 0u16;
        for (i, byte) in signature[32..].iter_mut().enumerate() {
            let sum = u16::from(*byte) + u16::from(GROUP_ORDER[i]) + carry;
            *byte = sum as u8;
            carry = sum >> 8;
        }
        assert!(!verify_signature(&public, &signature, b"message"));
    }

    #[test]
    fn low_order_and_non_canonical_points_are_refused() {
        // The all-zero key (order 4), the identity, and y = p.
        assert!(!public_key_is_acceptable(&[0; 32]));
        let mut identity = [0; 32];
        identity[0] = 1;
        assert!(!public_key_is_acceptable(&identity));
        let mut p = [0xff; 32];
        p[0] = 0xed;
        p[31] = 0x7f;
        assert!(!public_key_is_acceptable(&p));
        assert!(!public_key_is_acceptable(&[1; 31]));
    }
}

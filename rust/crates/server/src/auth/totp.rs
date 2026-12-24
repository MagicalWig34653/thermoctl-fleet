//! Authenticator codes (RFC 6238, SHA-1, six digits, 30 seconds) through
//! `totp-rs`, with `pyotp`'s handling of the typed code.

use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, utf8_percent_encode};
use totp_rs::{Algorithm, Builder, Secret};
use unicode_normalization::UnicodeNormalization;

use crate::crypto::{self, constant_time_eq};

const STEP: u64 = 30;

/// `urllib.parse.quote`'s default safe set.
const URI_COMPONENT: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~')
    .remove(b'/');

/// The time step whose code `code` is, within one step of `unix_seconds` and
/// after `last_used`. A used step never counts again.
pub fn verify(secret: &str, code: &str, unix_seconds: i64, last_used: Option<i64>) -> Option<i64> {
    let secret = Secret::try_from_base32(secret.trim_end_matches('=').to_ascii_uppercase()).ok()?;
    // Non-compliant only in the length check: `pyotp` takes short secrets.
    let totp = Builder::new()
        .with_algorithm(Algorithm::SHA1)
        .with_digits(6)
        .with_step_duration(STEP)
        .with_skew(0)
        .with_secret(secret)
        .build_noncompliant();
    let typed: String = code.nfkc().collect();
    let current = unix_seconds.div_euclid(STEP as i64);
    let mut matched = None;
    // Every step is computed and compared, whichever one matches.
    for step in current - 1..=current + 1 {
        let Ok(time) = u64::try_from(step * STEP as i64) else {
            continue;
        };
        let expected = totp.generate(time).to_string();
        let same = constant_time_eq(&expected, &typed);
        if same && matched.is_none() && last_used.is_none_or(|used| step > used) {
            matched = Some(step);
        }
    }
    matched
}

/// `pyotp.random_base32()`: 32 characters.
pub fn new_secret() -> Result<String, getrandom::Error> {
    Ok(Secret::from(crypto::random_bytes::<20>()?.to_vec()).to_base32())
}

/// `pyotp`'s provisioning URI for the authenticator app.
pub fn provisioning_uri(username: &str, secret: &str) -> String {
    let name = utf8_percent_encode(username, URI_COMPONENT);
    format!("otpauth://totp/thermoctl-fleet:{name}?secret={secret}&issuer=thermoctl-fleet")
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The secret of the RFC 6238 test vectors.
    const SECRET: &str = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ";

    #[test]
    fn the_rfc_codes_are_accepted_at_their_time() {
        for (time, code) in [
            (59, "287082"),
            (1_111_111_109, "081804"),
            (1_234_567_890, "005924"),
            (2_000_000_000, "279037"),
        ] {
            assert_eq!(verify(SECRET, code, time, None), Some(time / 30), "{time}");
        }
    }

    #[test]
    fn one_step_either_side_and_no_further() {
        let at = 2_000_000_000;
        for (offset, accepted) in [(-60, false), (-30, true), (30, true), (60, false)] {
            assert_eq!(
                verify(SECRET, "279037", at + offset, None).is_some(),
                accepted,
                "{offset}"
            );
        }
    }

    #[test]
    fn a_used_step_and_earlier_ones_are_refused() {
        let at = 2_000_000_000;
        let step = at / 30;
        assert_eq!(verify(SECRET, "279037", at, Some(step)), None);
        assert_eq!(verify(SECRET, "279037", at, Some(step + 1)), None);
        assert_eq!(verify(SECRET, "279037", at, Some(step - 1)), Some(step));
    }

    #[test]
    fn only_the_whole_code_counts() {
        for code in [
            "", "27903", "2790370", "279038", " 279037", "279037 ", "27 9037",
        ] {
            assert_eq!(verify(SECRET, code, 2_000_000_000, None), None, "{code:?}");
        }
        // As pyotp: compatibility forms of the digits are the same code.
        assert!(verify(SECRET, "２７９０３７", 2_000_000_000, None).is_some());
    }

    #[test]
    fn a_secret_that_is_no_base32_matches_nothing() {
        for secret in ["", "1!", "A"] {
            assert_eq!(
                verify(secret, "279037", 2_000_000_000, None),
                None,
                "{secret:?}"
            );
        }
    }

    #[test]
    fn a_new_secret_has_the_shape_pyotp_makes() {
        let secret = new_secret().unwrap();
        assert_eq!(secret.len(), 32);
        assert!(
            secret
                .bytes()
                .all(|b| matches!(b, b'A'..=b'Z' | b'2'..=b'7'))
        );
        assert_ne!(secret, new_secret().unwrap());
    }

    #[test]
    fn the_provisioning_uri_is_the_one_of_pyotp() {
        assert_eq!(
            provisioning_uri("anna b@x", SECRET),
            format!(
                "otpauth://totp/thermoctl-fleet:anna%20b%40x?secret={SECRET}&issuer=thermoctl-fleet"
            )
        );
    }
}

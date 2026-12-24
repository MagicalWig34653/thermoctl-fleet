//! Argon2 password hashes, compatible with `argon2-cffi`'s defaults.

use argon2::password_hash::{PasswordHasher, PasswordVerifier};
use argon2::{Algorithm, Argon2, Params, PasswordHash, Version};

pub const MIN_PASSWORD_LENGTH: usize = 12;

/// `None` only when the system cannot deliver randomness or memory.
pub fn hash(password: &str) -> Option<String> {
    let hash = argon2()?.hash_password(password.as_bytes()).ok()?;
    Some(hash.to_string())
}

fn argon2() -> Option<Argon2<'static>> {
    let params = Params::new(65_536, 3, 4, Some(32)).ok()?;
    Some(Argon2::new(Algorithm::Argon2id, Version::V0x13, params))
}

/// `false` for a wrong password and for a stored value that is no hash.
pub fn verify(stored: &str, password: &str) -> bool {
    let Ok(hash) = PasswordHash::new(stored) else {
        return false;
    };
    // Parameters and variant come from the stored value; the crate compares
    // the outputs in constant time.
    Argon2::default()
        .verify_password(password.as_bytes(), &hash)
        .is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Made by the Python service's `argon2-cffi` from a test password.
    const FROM_PYTHON: &str = "$argon2id$v=19$m=65536,t=3,p=4$xs9hYdE+7FaqURkfMKUu3w$//ZlN+ZPJhrfqviBHJ+NtkwQW8CdBSxyNFaj7BU8nhM";

    #[test]
    fn a_hash_made_by_python_is_verified() {
        assert!(verify(FROM_PYTHON, "correct horse battery"));
        assert!(!verify(FROM_PYTHON, "correct horse batterz"));
        assert!(!verify(FROM_PYTHON, ""));
    }

    #[test]
    fn a_new_hash_has_the_parameters_of_python() {
        let stored = hash("correct horse battery").unwrap();
        assert!(
            stored.starts_with("$argon2id$v=19$m=65536,t=3,p=4$"),
            "{stored}"
        );
        assert!(verify(&stored, "correct horse battery"));
        assert!(!verify(&stored, "another password"));
        assert_ne!(stored, hash("correct horse battery").unwrap());
    }

    #[test]
    fn a_stored_value_that_is_no_hash_lets_nobody_in() {
        for stored in ["", "x", "$argon2id$", "correct horse battery"] {
            assert!(!verify(stored, "correct horse battery"), "{stored}");
        }
    }
}

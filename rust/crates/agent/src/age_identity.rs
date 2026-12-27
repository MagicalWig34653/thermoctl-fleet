//! The device's age identity (port of `agent/age_identity.py`): generated
//! once, kept at mode 0600; only its public recipient leaves the device.

use std::path::{Path, PathBuf};

use age::secrecy::ExposeSecret;
use age::x25519::Identity;

use crate::pytext;
use crate::registration::create_private_dir;
use crate::safe_io::{self, StateError};

const FILENAME: &str = "age_identity.txt";

pub fn identity_path(data_dir: &Path) -> PathBuf {
    data_dir.join(FILENAME)
}

pub fn load_or_create_identity(data_dir: &Path) -> Result<Identity, StateError> {
    let path = identity_path(data_dir);
    if let Some(existing) = safe_io::read_text_safe(&path)? {
        return pytext::strip(&existing).parse().map_err(|_| {
            StateError::Unsafe(format!(
                "{} does not hold a valid age X25519 identity.",
                path.display()
            ))
        });
    }
    let identity = Identity::generate();
    create_private_dir(data_dir)?;
    let text = identity.to_string();
    let line = format!("{}\n", text.expose_secret());
    safe_io::write_bytes_safe(&path, line.as_bytes(), 0o600)?;
    Ok(identity)
}

pub fn recipient_for(identity: &Identity) -> String {
    identity.to_public().to_string()
}

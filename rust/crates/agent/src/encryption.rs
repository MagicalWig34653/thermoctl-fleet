//! age encryption of operational data to the landlord's recipients (port of
//! `agent/encryption.py`, specification sections 15.1, 15.3). The recipients
//! come from a local file, never from the cloud, and there is no plaintext
//! fallback.

use std::fmt;
use std::io::{self, Read, Write};
use std::path::Path;

use age::x25519::Recipient;

use crate::{pytext, safe_io};

pub const DEFAULT_RECIPIENTS_FILE: &str = "/boot/firmware/thermoctl/backup-recipients.txt";
pub const MIN_RECIPIENTS: usize = 2;

#[derive(Debug)]
pub struct RecipientsError(pub String);

impl fmt::Display for RecipientsError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl std::error::Error for RecipientsError {}

pub fn load_recipients(path: &Path) -> Result<Vec<Recipient>, RecipientsError> {
    let shown = path.display();
    let raw = safe_io::read_text_safe(path)
        .map_err(|_| {
            RecipientsError(format!(
                "{shown} is not safe to read (symlink or non-regular file) -- refusing to create \
                 an operational-data backup without it."
            ))
        })?
        .ok_or_else(|| {
            RecipientsError(format!(
                "{shown} does not exist -- an operational-data backup cannot be created without \
                 at least two age recipients (docs/specification.md section 15.1)."
            ))
        })?;
    let mut parsed = 0;
    let mut recipients: Vec<(String, Recipient)> = Vec::new();
    for (index, line) in pytext::splitlines(&raw).into_iter().enumerate() {
        let line = pytext::strip(line);
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        // The line is not quoted: it may be a secret key pasted by mistake.
        let recipient: Recipient = line.parse().map_err(|_| {
            RecipientsError(format!(
                "{shown}:{}: not a valid age X25519 recipient.",
                index + 1
            ))
        })?;
        parsed += 1;
        let canonical = recipient.to_string();
        if !recipients.iter().any(|(known, _)| *known == canonical) {
            recipients.push((canonical, recipient));
        }
    }
    if parsed < MIN_RECIPIENTS {
        return Err(RecipientsError(format!(
            "{shown} contains {parsed} valid recipient(s), need at least {MIN_RECIPIENTS} \
             (project owner decision: the everyday key and one offline key)."
        )));
    }
    if recipients.len() < MIN_RECIPIENTS {
        return Err(RecipientsError(format!(
            "{shown} contains {parsed} recipient line(s) but only {} distinct recipient(s) -- \
             need at least {MIN_RECIPIENTS} *different* recipients (project owner decision: the \
             everyday key and one offline key, not the same key twice).",
            recipients.len()
        )));
    }
    Ok(recipients
        .into_iter()
        .map(|(_, recipient)| recipient)
        .collect())
}

/// Binary age format, streamed: `age -d -i key.txt <file>` reads it.
pub fn encrypt_stream(
    source: &mut dyn Read,
    destination: &mut dyn Write,
    recipients: &[Recipient],
) -> io::Result<()> {
    let recipients = recipients.iter().map(|r| r as &dyn age::Recipient);
    let encryptor = age::Encryptor::with_recipients(recipients).map_err(io::Error::other)?;
    let mut writer = encryptor.wrap_output(destination)?;
    io::copy(source, &mut writer)?;
    writer.finish()?;
    Ok(())
}

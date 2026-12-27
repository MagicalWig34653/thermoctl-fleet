//! The status file and the atomic write, plus Go's JSON string encoding.

use crate::{gopath, sync_dir, validate::create_temp_in_dir};
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

pub struct Status<'a> {
    pub backup_id: &'a str,
    pub result: &'a str,
    pub detail: &'a str,
    pub timestamp: i64,
}

/// A string as Go's encoding/json writes it, HTML characters escaped.
pub fn json_string(text: &str) -> String {
    let mut out = String::from("\"");
    for c in text.chars() {
        match c {
            '"' | '\\' => out.extend(['\\', c]),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\0'..='\x1f' | '<' | '>' | '&' | '\u{2028}' | '\u{2029}' => {
                out += &format!("\\u{:04x}", u32::from(c));
            }
            c => out.push(c),
        }
    }
    out + "\""
}

/// Temporary file in the same directory, fsync, chmod, rename, fsync of the directory:
/// never half a file, and a power cut cannot undo the rename.
pub fn write_file_atomic(path: &Path, data: &[u8], mode: u32) -> Result<(), String> {
    let dir = gopath::dir(path);
    let (mut file, temp) = create_temp_in_dir(&dir).map_err(|e| {
        let dir = dir.display();
        format!("creating temporary file in {dir}: {e}")
    })?;
    let result = (|| {
        file.write_all(data)
            .map_err(|e| format!("writing temporary file: {e}"))?;
        file.sync_all()
            .map_err(|e| format!("fsyncing temporary file: {e}"))?;
        drop(file);
        std::fs::set_permissions(&temp, std::fs::Permissions::from_mode(mode))
            .map_err(|e| format!("chmod temporary file: {e}"))?;
        std::fs::rename(&temp, path).map_err(|e| format!("renaming file into place: {e}"))?;
        sync_dir(&dir).map_err(|e| format!("fsyncing {}: {e}", dir.display()))
    })();
    // As Go's deferred remove: finds nothing after a successful rename.
    let _ = std::fs::remove_file(&temp);
    result
}

/// World-readable: the agent container reads it.
pub fn write_status_file(path: &Path, status: &Status) -> Result<(), String> {
    let data = format!(
        "{{\n  \"backup_id\": {},\n  \"result\": {},\n  \"detail\": {},\n  \"timestamp\": {}\n}}\n",
        json_string(status.backup_id),
        json_string(status.result),
        json_string(status.detail),
        status.timestamp
    );
    write_file_atomic(path, data.as_bytes(), 0o644)
}

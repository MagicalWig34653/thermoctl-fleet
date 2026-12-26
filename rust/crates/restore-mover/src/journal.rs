//! The pre-rename journal. It decides whether a later run may go on although the live store
//! is not empty, and it is never trusted by its mere presence.

use crate::manifest::{Manifest, Slice, object, parse_json, string};
use crate::status::{json_string, write_file_atomic};
use crate::validate::hex;
use crate::{Targets, known_live_paths, open_regular_no_follow, stat};
use sha2::{Digest, Sha256};
use std::io::Read;
use std::path::Path;

pub const MAX_JOURNAL_BYTES: usize = 64 * 1024;
const MAX_LIVE_FILE_BYTES: u64 = 256 * 1024 * 1024;

pub struct Journal {
    pub backup_id: String,
    /// Of the whole manifest file: a backup id could be reused.
    pub manifest_sha256: String,
    pub files: Vec<JournalFile>,
}

#[derive(Default, Clone)]
pub struct JournalFile {
    pub final_path: String,
    pub sha256: String,
}

pub fn sha256_hex(data: &[u8]) -> String {
    hex(&Sha256::digest(data))
}

/// Mode 0600: the agent has no reason to read it.
pub fn write_journal(path: &Path, journal: &Journal) -> Result<(), String> {
    let files: Vec<String> = journal
        .files
        .iter()
        .map(|f| {
            format!(
                "    {{\n      \"final_path\": {},\n      \"sha256\": {}\n    }}",
                json_string(&f.final_path),
                json_string(&f.sha256)
            )
        })
        .collect();
    let files = match files.is_empty() {
        true => "[]".to_owned(),
        false => format!("[\n{}\n  ]", files.join(",\n")),
    };
    let data = format!(
        "{{\n  \"backup_id\": {},\n  \"manifest_sha256\": {},\n  \"files\": {files}\n}}\n",
        json_string(&journal.backup_id),
        json_string(&journal.manifest_sha256)
    );
    write_file_atomic(path, data.as_bytes(), 0o600)
}

/// None for a missing, unsafe, oversized or broken journal alike.
pub fn read_journal(path: &Path) -> Option<Journal> {
    let (file, _) = open_regular_no_follow(path).ok()?;
    let mut data = Vec::new();
    let mut limited = file.take(MAX_JOURNAL_BYTES as u64 + 1);
    limited.read_to_end(&mut data).ok()?;
    if data.len() > MAX_JOURNAL_BYTES {
        return None;
    }
    let (mut backup_id, mut manifest_sha256) = (String::new(), String::new());
    let mut files = Slice::<JournalFile>::new();
    object(parse_json(&data)?, |key, value| match key {
        "backup_id" => string(&mut backup_id, value),
        "manifest_sha256" => string(&mut manifest_sha256, value),
        "files" => files.decode(value, |file, value| {
            object(value, |key, value| match key {
                "final_path" => string(&mut file.final_path, value),
                "sha256" => string(&mut file.sha256, value),
                _ => Some(()),
            })
        }),
        _ => Some(()),
    })?;
    Some(Journal {
        backup_id,
        manifest_sha256,
        files: files.into_vec(),
    })
}

fn sha256_of_live_file(path: &Path) -> Option<String> {
    let (file, _) = open_regular_no_follow(path).ok()?;
    let mut limited = file.take(MAX_LIVE_FILE_BYTES + 1);
    let mut hash = Sha256::new();
    std::io::copy(&mut limited, &mut hash).ok()?;
    Some(hex(&hash.finalize()))
}

/// Whether every file of the journal is at its final path with the recorded content.
pub fn everything_in_place(journal: &Journal) -> bool {
    let in_place =
        |f: &JournalFile| sha256_of_live_file(Path::new(&f.final_path)).as_ref() == Some(&f.sha256);
    !journal.files.is_empty() && journal.files.iter().all(in_place)
}

/// Only if the journal names exactly this manifest and every existing live file is one it
/// recorded, with the recorded content.
pub fn can_resume_finalize(
    journal_path: &Path,
    manifest: &Manifest,
    manifest_sha256: &str,
    targets: &Targets,
) -> bool {
    let Some(journal) = read_journal(journal_path) else {
        return false;
    };
    if journal.backup_id != manifest.backup_id || journal.manifest_sha256 != manifest_sha256 {
        return false;
    }
    known_live_paths(targets)
        .iter()
        .all(|live| match stat(live) {
            Ok(None) => true,
            Ok(Some(_)) => {
                let recorded = journal
                    .files
                    .iter()
                    .rfind(|f| Path::new(&f.final_path).as_os_str() == live.as_os_str());
                recorded.is_some_and(|f| sha256_of_live_file(live).as_ref() == Some(&f.sha256))
            }
            Err(_) => false,
        })
}

//! Ports of mover_test.go, stagingroot_test.go and validate_test.go, plus the recorded
//! manifest contract.

use crate::journal::{
    Journal, JournalFile, MAX_JOURNAL_BYTES, can_resume_finalize, read_journal, sha256_hex,
    write_journal,
};
use crate::manifest::{
    Manifest, ManifestFile, decode_manifest, is_safe_manifest_path, parse_manifest,
    validate_manifest_shape,
};
use crate::staging::{StagingRoot, set_post_lstat_hook};
use crate::status::{Status, write_status_file};
use crate::validate::{
    Prepared, apply_destination_ownership, cleanup_prepared, create_temp_in_dir, validate_all,
};
use crate::{
    Config, Error, Targets, detail, detail_of, finalize_all, is_dir_no_symlink, parse_flags,
    remove_staging_contents, run,
};
use serde_json::Value;
use std::fs;
use std::io::Read;
use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

const NOW: i64 = 2_000_000_000;
const DB: &[u8] = b"thermoctl-db-bytes";
const Z2M: &[u8] = b"z2m-db-bytes";
const BACKUP: &[u8] = b"z2m-backup-bytes";

fn warn(_: &str) {}

struct TempDir(PathBuf);
impl TempDir {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("mover-{}-{n}", std::process::id()));
        fs::create_dir_all(&dir).expect("temp dir");
        TempDir(dir)
    }
    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn write(path: impl AsRef<Path>, data: &[u8]) {
    let path = path.as_ref();
    fs::create_dir_all(path.parent().expect("parent")).expect("mkdir");
    fs::write(path, data).expect("write");
}

fn exists(path: impl AsRef<Path>) -> bool {
    path.as_ref().exists()
}

fn read(path: impl AsRef<Path>) -> Vec<u8> {
    fs::read(path).expect("read")
}

fn entries(path: &Path) -> usize {
    fs::read_dir(path).expect("list").count()
}

/// A valid staging directory and an empty live destination.
struct Setup {
    dir: TempDir,
    staging: PathBuf,
    db: PathBuf,
    z2m: PathBuf,
    status: PathBuf,
    journal: PathBuf,
}

impl Setup {
    fn new() -> Self {
        let dir = TempDir::new();
        let s = Setup {
            staging: dir.path("staging"),
            db: dir.path("live/thermoctl/thermoctl.db"),
            z2m: dir.path("live/zigbee2mqtt"),
            status: dir.path("status/status.json"),
            journal: dir.path("status/journal.json"),
            dir,
        };
        for d in [
            s.db.parent().expect("parent"),
            &s.z2m,
            &s.dir.path("status"),
        ] {
            fs::create_dir_all(d).expect("mkdir");
        }
        write(s.staging.join("thermoctl.db"), DB);
        write(s.staging.join("zigbee2mqtt/database.db"), Z2M);
        write(
            s.staging.join("zigbee2mqtt/coordinator_backup.json"),
            BACKUP,
        );
        s.write_manifest(&default_manifest());
        s
    }
    fn manifest_path(&self) -> PathBuf {
        self.staging.join("manifest.json")
    }
    fn write_manifest(&self, m: &Manifest) {
        write(self.manifest_path(), &manifest_json(m));
    }
    fn config(&self) -> Config {
        Config {
            staging_dir: self.staging.clone(),
            thermoctl_db: self.db.clone(),
            zigbee2mqtt_dir: self.z2m.clone(),
            status_file: self.status.clone(),
            journal_file: self.journal.clone(),
        }
    }
    fn targets(&self) -> Targets {
        Targets {
            thermoctl_db: self.db.clone(),
            zigbee2mqtt_dir: self.z2m.clone(),
        }
    }
    fn run(&self) -> i32 {
        run(&self.config(), &warn, &|| NOW)
    }
    /// (result, detail, backup_id) of the status file.
    fn read_status(&self) -> (String, String, String) {
        let v: Value = serde_json::from_slice(&read(&self.status)).expect("status JSON");
        assert_eq!(v["timestamp"], NOW);
        let text = |k: &str| v[k].as_str().expect("string").to_owned();
        (text("result"), text("detail"), text("backup_id"))
    }
    /// Runs, expects a refusal with exactly this detail.
    fn refused(&self, want: &str) {
        assert_eq!(self.run(), 1);
        let (result, got, _) = self.read_status();
        assert_eq!((result.as_str(), got.as_str()), ("failure", want));
    }
    fn leftover_temps(&self) -> Vec<PathBuf> {
        fn walk(dir: &Path, found: &mut Vec<PathBuf>) {
            for e in fs::read_dir(dir).into_iter().flatten().flatten() {
                let name = e.file_name().to_string_lossy().into_owned();
                if e.file_type().is_ok_and(|t| t.is_dir()) {
                    walk(&e.path(), found);
                } else if name.starts_with(".thermoctl-restore-mover-") {
                    found.push(e.path());
                }
            }
        }
        let mut found = Vec::new();
        walk(&self.dir.0, &mut found);
        found
    }
}

fn entry(path: &str, data: &[u8]) -> ManifestFile {
    ManifestFile {
        path: path.into(),
        size_bytes: data.len() as i64,
        sha256: sha256_hex(data),
    }
}

fn default_manifest() -> Manifest {
    Manifest {
        backup_id: "backup-1".into(),
        files: vec![
            entry("thermoctl.db", DB),
            entry("zigbee2mqtt/database.db", Z2M),
            entry("zigbee2mqtt/coordinator_backup.json", BACKUP),
        ],
    }
}

fn manifest_json(m: &Manifest) -> Vec<u8> {
    let files: Vec<Value> = m
        .files
        .iter()
        .map(
            |f| serde_json::json!({"path": f.path, "size_bytes": f.size_bytes, "sha256": f.sha256}),
        )
        .collect();
    let doc = serde_json::json!({"backup_id": m.backup_id, "staged_at": "2026-09-29T00:00:00Z", "files": files});
    serde_json::to_vec(&doc).expect("JSON")
}

fn changed(change: impl FnOnce(&mut Manifest)) -> Manifest {
    let mut m = default_manifest();
    change(&mut m);
    m
}

#[test]
fn no_manifest_is_a_no_op() {
    let s = Setup::new();
    fs::remove_file(s.manifest_path()).expect("remove");
    assert_eq!(s.run(), 0);
    assert!(!exists(&s.status));
}

#[test]
fn the_status_carries_the_time_of_the_outcome() {
    let s = Setup::new();
    let now = || NOW + i64::from(exists(&s.db));
    assert_eq!(run(&s.config(), &warn, &now), 0);
    let status: Value = serde_json::from_slice(&read(&s.status)).expect("status JSON");
    assert_eq!(status["timestamp"], NOW + 1);
}

#[test]
fn success() {
    let s = Setup::new();
    assert_eq!(s.run(), 0);
    assert_eq!(
        s.read_status(),
        ("success".into(), "applied".into(), "backup-1".into())
    );
    assert!(exists(&s.staging) && entries(&s.staging) == 0);
    assert!(!exists(&s.journal));
    assert_eq!(read(&s.db), DB);
    assert_eq!(read(s.z2m.join("database.db")), Z2M);
    let meta = fs::symlink_metadata(&s.db).expect("stat");
    assert!(meta.is_file() && meta.nlink() == 1);
    assert_eq!(meta.permissions().mode() & 0o777, 0o644);
    let status = fs::metadata(&s.status).expect("stat");
    assert_eq!(status.permissions().mode() & 0o777, 0o644);
    assert!(s.leftover_temps().is_empty());
}

#[test]
fn live_store_not_empty() {
    for name in [
        "live/thermoctl/thermoctl.db",
        "live/zigbee2mqtt/database.db",
    ] {
        let s = Setup::new();
        write(s.dir.path(name), b"already-there");
        s.refused(detail::LIVE_STORE_NOT_EMPTY);
        assert!(exists(s.manifest_path()));
    }
}

#[test]
fn empty_thermoctl_db_still_counts_as_empty() {
    let s = Setup::new();
    write(&s.db, b"");
    assert_eq!(s.run(), 0);
}

#[test]
fn tampered_hash_size_or_missing_file_refused() {
    let s = Setup::new();
    s.write_manifest(&changed(|m| m.files[0].sha256 = "0".repeat(64)));
    s.refused(detail::HASH_MISMATCH);
    assert!(!exists(&s.db) && s.leftover_temps().is_empty());

    let s = Setup::new();
    s.write_manifest(&changed(|m| m.files[0].size_bytes = 999_999));
    s.refused(detail::SIZE_MISMATCH);

    let s = Setup::new();
    fs::remove_file(s.staging.join("thermoctl.db")).expect("remove");
    s.refused(detail::FILE_MISSING);
}

#[test]
fn unlisted_entries_refused() {
    for name in ["unexpected.txt", "zigbee2mqtt/unexpected.txt"] {
        let s = Setup::new();
        write(s.staging.join(name), b"surprise");
        s.refused(detail::UNEXPECTED_ENTRY);
    }
    let s = Setup::new();
    s.write_manifest(&changed(|m| m.files.truncate(1)));
    s.refused(detail::UNEXPECTED_ENTRY);
}

#[test]
fn symlink_and_hard_link_in_staging_refused() {
    let s = Setup::new();
    write(s.dir.path("secret.txt"), b"outside staging");
    fs::remove_file(s.staging.join("thermoctl.db")).expect("remove");
    symlink(s.dir.path("secret.txt"), s.staging.join("thermoctl.db")).expect("symlink");
    s.refused(detail::NOT_REGULAR_FILE);

    let s = Setup::new();
    fs::hard_link(s.staging.join("thermoctl.db"), s.dir.path("outside")).expect("link");
    s.refused(detail::HARD_LINKED_FILE);
    assert!(!exists(&s.db));
}

#[test]
fn symlinked_directories_refused() {
    let s = Setup::new();
    let moved = s.dir.path("staging-link");
    fs::rename(&s.staging, &moved).expect("rename");
    symlink(&moved, &s.staging).expect("symlink");
    s.refused(detail::UNSAFE_STAGING);

    let s = Setup::new();
    let moved = s.dir.path("zigbee2mqtt-real");
    fs::rename(s.staging.join("zigbee2mqtt"), &moved).expect("rename");
    symlink(&moved, s.staging.join("zigbee2mqtt")).expect("symlink");
    s.refused(detail::UNSAFE_STAGING);

    let s = Setup::new();
    let moved = s.dir.path("live/z2m-real");
    fs::rename(&s.z2m, &moved).expect("rename");
    symlink(&moved, &s.z2m).expect("symlink");
    s.refused(detail::UNSAFE_DESTINATION);
    assert!(s.leftover_temps().is_empty());
}

#[test]
fn bad_manifest_paths_refused() {
    for (path, want) in [
        ("../escape.db", detail::UNSAFE_PATH),
        ("/etc/passwd", detail::UNSAFE_PATH),
    ] {
        let s = Setup::new();
        s.write_manifest(&changed(|m| m.files[0].path = path.into()));
        s.refused(want);
    }
    let s = Setup::new();
    s.write_manifest(&changed(|m| {
        m.files[0].path = "not-on-the-allowlist.db".into()
    }));
    write(s.staging.join("not-on-the-allowlist.db"), DB);
    fs::remove_file(s.staging.join("thermoctl.db")).expect("remove");
    s.refused(detail::UNKNOWN_FILE_NAME);
}

#[test]
fn malformed_oversized_and_anonymous_manifests_refused() {
    let s = Setup::new();
    write(s.manifest_path(), b"{not valid json");
    s.refused(detail::MANIFEST_MALFORMED);
    assert_eq!(s.read_status().2, "");

    let s = Setup::new();
    write(s.manifest_path(), &vec![b'a'; 64 * 1024 + 1024]);
    s.refused(detail::MANIFEST_TOO_LARGE);
    assert_eq!(s.read_status().2, "");

    let s = Setup::new();
    s.write_manifest(&changed(|m| m.backup_id.clear()));
    s.refused(detail::MANIFEST_MALFORMED);
}

#[test]
fn destination_directory_missing_refused() {
    let s = Setup::new();
    fs::remove_dir(&s.z2m).expect("remove");
    s.refused(detail::DESTINATION_MISSING);
}

#[test]
fn finalize_partial_failure_keeps_renamed_and_removes_pending_temps() {
    let (one, two) = (TempDir::new(), TempDir::new());
    let (file1, temp1) = create_temp_in_dir(&one.0).expect("temp");
    drop(file1);
    fs::write(&temp1, "content-1").expect("write");
    let (_, temp2) = create_temp_in_dir(&two.0).expect("temp");
    // A directory at the final name makes this rename fail.
    fs::create_dir(two.path("final-2.db")).expect("mkdir");
    let prepared = [
        Prepared {
            temp: temp1,
            destination: one.path("final-1.db"),
            sha256: String::new(),
        },
        Prepared {
            temp: temp2.clone(),
            destination: two.path("final-2.db"),
            sha256: String::new(),
        },
    ];
    assert_eq!(finalize_all(&prepared, &warn), (1, 2));
    assert_eq!(read(one.path("final-1.db")), b"content-1");
    assert!(!exists(temp2));
}

#[test]
fn read_only_destination_is_reported_and_nothing_moves() {
    let s = Setup::new();
    fs::set_permissions(&s.z2m, fs::Permissions::from_mode(0o500)).expect("chmod");
    let probe = create_temp_in_dir(&s.z2m);
    if probe.is_err() {
        assert_eq!(s.run(), 1);
        assert_eq!(s.read_status().1, detail::DESTINATION_WRITE);
        assert!(!exists(&s.db) && exists(s.manifest_path()));
        assert!(s.leftover_temps().is_empty());
    }
    fs::set_permissions(&s.z2m, fs::Permissions::from_mode(0o755)).expect("chmod");
}

#[test]
fn second_run_after_success_changes_nothing() {
    let s = Setup::new();
    assert_eq!(s.run(), 0);
    let before = read(&s.status);
    assert_eq!(run(&s.config(), &warn, &|| NOW + 9), 0);
    assert_eq!(read(&s.status), before);
}

fn journal_for(files: &[(PathBuf, &[u8])]) -> Journal {
    Journal {
        backup_id: "backup-1".into(),
        manifest_sha256: sha256_hex(&manifest_json(&default_manifest())),
        files: files
            .iter()
            .map(|(path, data)| JournalFile {
                final_path: path.to_string_lossy().into_owned(),
                sha256: sha256_hex(data),
            })
            .collect(),
    }
}

/// The state a partial finalize leaves: two files renamed, the third still only staged.
fn partial_finalize() -> Setup {
    let s = Setup::new();
    let files = [
        (s.db.clone(), DB),
        (s.z2m.join("database.db"), Z2M),
        (s.z2m.join("coordinator_backup.json"), BACKUP),
    ];
    write_journal(&s.journal, &journal_for(&files)).expect("journal");
    write(&s.db, DB);
    write(s.z2m.join("database.db"), Z2M);
    s
}

#[test]
fn partial_finalize_is_resumed() {
    let s = partial_finalize();
    assert_eq!(s.run(), 0);
    assert_eq!(s.read_status().1, "applied");
    assert!(!exists(&s.journal) && entries(&s.staging) == 0);
    assert_eq!(read(s.z2m.join("coordinator_backup.json")), BACKUP);
}

#[test]
fn partial_finalize_is_resumed_with_a_trailing_slash() {
    let s = partial_finalize();
    let mut config = s.config();
    config.zigbee2mqtt_dir.as_mut_os_string().push("/");
    assert_eq!(run(&config, &warn, &|| NOW), 0);
    assert_eq!(s.read_status().1, "applied");
}

/// A power cut in the cleanup: everything is in place, the journal is there, and the
/// named staged entries are already gone.
fn cut_off_during_cleanup(gone: &[&str]) -> Setup {
    let s = partial_finalize();
    write(s.z2m.join("coordinator_backup.json"), BACKUP);
    for name in gone {
        let path = s.staging.join(name);
        if path.is_dir() {
            fs::remove_dir_all(path).expect("remove");
        } else {
            fs::remove_file(path).expect("remove");
        }
    }
    s
}

#[test]
fn a_cleanup_that_was_cut_off_is_finished() {
    let steps: [&[&str]; 4] = [
        &[],
        &["thermoctl.db"],
        &["thermoctl.db", "zigbee2mqtt"],
        &["thermoctl.db", "zigbee2mqtt", "manifest.json"],
    ];
    for gone in steps {
        let s = cut_off_during_cleanup(gone);
        assert_eq!(s.run(), 0, "{gone:?}");
        let want = ("success", "applied", "backup-1");
        let (result, detail, id) = s.read_status();
        assert_eq!((result.as_str(), detail.as_str(), id.as_str()), want);
        assert_eq!(entries(&s.staging), 0, "{gone:?}");
        assert!(!exists(&s.journal), "{gone:?}");
    }
}

#[test]
fn without_a_manifest_a_changed_live_file_reports_nothing() {
    let s = cut_off_during_cleanup(&["thermoctl.db", "zigbee2mqtt", "manifest.json"]);
    write(&s.db, b"written since");
    assert_eq!(s.run(), 0);
    assert!(!exists(&s.status) && exists(&s.journal));
}

#[test]
fn resume_refused_without_a_matching_journal() {
    let s = partial_finalize();
    write(&s.db, b"tampered-between-runs");
    s.refused(detail::LIVE_STORE_NOT_EMPTY);

    let s = partial_finalize();
    s.write_manifest(&changed(|m| m.backup_id = "backup-2".into()));
    s.refused(detail::LIVE_STORE_NOT_EMPTY);

    let s = partial_finalize();
    fs::remove_file(&s.journal).expect("remove");
    s.refused(detail::LIVE_STORE_NOT_EMPTY);

    let s = partial_finalize();
    write(&s.journal, b"not valid json");
    s.refused(detail::LIVE_STORE_NOT_EMPTY);

    let s = partial_finalize();
    let elsewhere = s.dir.path("elsewhere.json");
    fs::rename(&s.journal, &elsewhere).expect("rename");
    symlink(&elsewhere, &s.journal).expect("symlink");
    s.refused(detail::LIVE_STORE_NOT_EMPTY);
}

#[test]
fn oversized_journal_refused() {
    let dir = TempDir::new();
    write(dir.path("journal.json"), &vec![0; MAX_JOURNAL_BYTES + 1]);
    assert!(read_journal(&dir.path("journal.json")).is_none());
}

#[test]
fn live_file_not_in_journal_refuses_resume() {
    let s = Setup::new();
    write_journal(&s.journal, &journal_for(&[(s.db.clone(), DB)])).expect("journal");
    write(&s.db, DB);
    write(s.z2m.join("database.db"), b"unaccounted-for");
    let sha = sha256_hex(&manifest_json(&default_manifest()));
    assert!(!can_resume_finalize(
        &s.journal,
        &default_manifest(),
        &sha,
        &s.targets()
    ));
}

#[test]
fn journal_format_matches_go() {
    let dir = TempDir::new();
    let journal = Journal {
        backup_id: "a<b>&\"\\\u{1}\u{8}\u{c}\n\r\t\u{7f}\u{2028}\u{e4}".into(),
        manifest_sha256: "m".into(),
        files: vec![JournalFile {
            final_path: "/p".into(),
            sha256: "s".into(),
        }],
    };
    write_journal(&dir.path("j"), &journal).expect("write");
    let want = "{\n  \"backup_id\": \"a\\u003cb\\u003e\\u0026\\\"\\\\\\u0001\\b\\f\\n\\r\\t\u{7f}\\u2028\u{e4}\",\n  \"manifest_sha256\": \"m\",\n  \"files\": [\n    {\n      \"final_path\": \"/p\",\n      \"sha256\": \"s\"\n    }\n  ]\n}\n";
    assert_eq!(String::from_utf8_lossy(&read(dir.path("j"))), want);
    let meta = fs::metadata(dir.path("j")).expect("stat");
    assert_eq!(meta.permissions().mode() & 0o777, 0o600);
    let back = read_journal(&dir.path("j")).expect("read back");
    assert_eq!(back.backup_id, journal.backup_id);
}

#[test]
fn open_descriptor_is_immune_to_a_later_path_swap() {
    let dir = TempDir::new();
    write(dir.path("thermoctl.db"), b"original-validated-content");
    let mut sr = open_root(&dir.0);
    let (mut file, size) = sr.open_entry("thermoctl.db").expect("open");
    assert_eq!(size, 26);
    write(dir.path("outside.txt"), b"attacker-controlled");
    fs::remove_file(dir.path("thermoctl.db")).expect("remove");
    symlink(dir.path("outside.txt"), dir.path("thermoctl.db")).expect("symlink");
    let mut got = Vec::new();
    file.read_to_end(&mut got).expect("read");
    assert_eq!(got, b"original-validated-content");
}

fn open_root(dir: &Path) -> StagingRoot {
    StagingRoot::open(dir).expect("open").expect("present")
}

fn move_all(s: &Setup, sr: &mut StagingRoot) {
    let prepared = validate_all(sr, &default_manifest(), &s.targets()).expect("validate");
    assert_eq!(finalize_all(&prepared, &warn), (3, 3));
}

#[test]
fn cleanup_immune_to_zigbee_subdir_swap() {
    let s = Setup::new();
    let mut sr = open_root(&s.staging);
    move_all(&s, &mut sr);
    let sub = s.staging.join("zigbee2mqtt");
    fs::remove_dir_all(&sub).expect("remove");
    symlink(&s.z2m, &sub).expect("symlink");
    assert!(remove_staging_contents(&mut sr, &default_manifest()).is_err());
    assert_eq!(read(s.z2m.join("database.db")), Z2M);
    assert_eq!(read(s.z2m.join("coordinator_backup.json")), BACKUP);
    assert!(fs::symlink_metadata(&sub).expect("stat").is_symlink());
}

#[test]
fn cleanup_immune_to_staging_dir_swap() {
    let s = Setup::new();
    let mut sr = open_root(&s.staging);
    move_all(&s, &mut sr);
    let moved = s.dir.path("moved-elsewhere");
    fs::rename(&s.staging, &moved).expect("rename");
    symlink(&s.z2m, &s.staging).expect("symlink");
    remove_staging_contents(&mut sr, &default_manifest()).expect("cleanup");
    assert!(exists(s.z2m.join("database.db")));
    assert!(exists(s.z2m.join("coordinator_backup.json")));
    assert_eq!(entries(&moved), 0);
}

#[test]
fn symlinked_decoy_subdir_with_matching_hashes_refused() {
    let s = Setup::new();
    let decoy = s.dir.path("decoy");
    fs::rename(s.staging.join("zigbee2mqtt"), &decoy).expect("rename");
    symlink(&decoy, s.staging.join("zigbee2mqtt")).expect("symlink");
    let mut sr = open_root(&s.staging);
    assert!(validate_all(&mut sr, &default_manifest(), &s.targets()).is_err());
    assert!(!exists(s.z2m.join("database.db")));
    assert!(!exists(s.z2m.join("coordinator_backup.json")));
}

#[test]
fn symlink_to_another_staged_file_refused() {
    let s = Setup::new();
    fs::remove_file(s.staging.join("thermoctl.db")).expect("remove");
    symlink("zigbee2mqtt/database.db", s.staging.join("thermoctl.db")).expect("symlink");
    let mut sr = open_root(&s.staging);
    let error = validate_all(&mut sr, &default_manifest(), &s.targets())
        .err()
        .expect("refused");
    assert_eq!(detail_of(&error, ""), detail::NOT_REGULAR_FILE);
}

#[test]
fn removal_helpers() {
    let dir = TempDir::new();
    let mut sr = open_root(&dir.0);
    sr.remove_entry("thermoctl.db").expect("absent is fine");
    sr.remove_entry("zigbee2mqtt/database.db")
        .expect("absent dir is fine");
    sr.remove_zigbee_dir().expect("absent is fine");
    sr.remove_manifest().expect("absent is fine");

    write(dir.path("thermoctl.db"), b"x");
    sr.remove_entry("thermoctl.db").expect("remove");
    assert!(!exists(dir.path("thermoctl.db")));
    write(dir.path("manifest.json"), b"{}");
    sr.remove_manifest().expect("remove");
    assert!(!exists(dir.path("manifest.json")));

    for name in ["thermoctl.db", "manifest.json"] {
        fs::create_dir(dir.path(name)).expect("mkdir");
    }
    assert!(sr.remove_entry("thermoctl.db").is_err());
    assert!(sr.remove_manifest().is_err());
    assert!(exists(dir.path("thermoctl.db")));

    write(dir.path("zigbee2mqtt/leftover.txt"), b"x");
    assert!(sr.remove_zigbee_dir().is_err());
    fs::remove_file(dir.path("zigbee2mqtt/leftover.txt")).expect("remove");
    sr.remove_zigbee_dir().expect("empty dir");
    assert!(!exists(dir.path("zigbee2mqtt")));

    let elsewhere = TempDir::new();
    symlink(&elsewhere.0, dir.path("zigbee2mqtt")).expect("symlink");
    assert!(sr.remove_zigbee_dir().is_err());
    assert!(fs::symlink_metadata(dir.path("zigbee2mqtt")).is_ok());
}

#[test]
fn open_entry_cases() {
    let dir = TempDir::new();
    let mut sr = open_root(&dir.0);
    assert!(matches!(
        sr.open_entry("thermoctl.db"),
        Err(Error::NotFound)
    ));
    write(dir.path("thermoctl.db"), b"hello");
    assert_eq!(sr.open_entry("thermoctl.db").expect("open").1, 5);
    fs::hard_link(dir.path("thermoctl.db"), dir.path("other")).expect("link");
    assert!(matches!(
        sr.open_entry("thermoctl.db"),
        Err(Error::HardLinked)
    ));
    fs::remove_file(dir.path("thermoctl.db")).expect("remove");
    symlink(dir.path("other"), dir.path("thermoctl.db")).expect("symlink");
    assert!(matches!(
        sr.open_entry("thermoctl.db"),
        Err(Error::NotRegular)
    ));
}

/// Swaps `name` between the lstat and the open.
fn swap_after_lstat(dir: &TempDir, name: &str, hard: bool) {
    let (path, decoy) = (dir.path(name), dir.path("decoy"));
    write(&decoy, br#"{"backup_id":"decoy"}"#);
    set_post_lstat_hook(Some(Box::new(move || {
        fs::remove_file(&path).expect("remove");
        if hard {
            fs::hard_link(&decoy, &path).expect("link");
        } else {
            symlink("decoy", &path).expect("symlink");
        }
    })));
}

#[test]
fn swap_between_lstat_and_open_refused() {
    for hard in [false, true] {
        let dir = TempDir::new();
        write(dir.path("thermoctl.db"), b"real-staged-bytes");
        write(dir.path("manifest.json"), b"{}");
        let mut sr = open_root(&dir.0);
        swap_after_lstat(&dir, "thermoctl.db", hard);
        assert!(sr.open_entry("thermoctl.db").is_err(), "hard={hard}");
        swap_after_lstat(&dir, "manifest.json", hard);
        assert!(sr.read_manifest_bytes().is_err(), "hard={hard}");
        set_post_lstat_hook(None);
    }
}

#[test]
fn unswapped_files_pass_with_a_hook_installed() {
    let dir = TempDir::new();
    write(dir.path("thermoctl.db"), b"hello");
    write(dir.path("manifest.json"), b"{}");
    let mut sr = open_root(&dir.0);
    static RAN: AtomicUsize = AtomicUsize::new(0);
    set_post_lstat_hook(Some(Box::new(|| {
        RAN.fetch_add(1, Ordering::Relaxed);
    })));
    assert_eq!(sr.open_entry("thermoctl.db").expect("open").1, 5);
    assert_eq!(
        sr.read_manifest_bytes().expect("read"),
        Some(b"{}".to_vec())
    );
    set_post_lstat_hook(None);
    assert_eq!(RAN.load(Ordering::Relaxed), 2);
}

#[test]
fn zigbee_file_and_staging_root_shapes() {
    let dir = TempDir::new();
    write(dir.path("zigbee2mqtt"), b"not a directory");
    assert!(open_root(&dir.0).zigbee_names().is_err());
    assert!(
        StagingRoot::open(&dir.path("absent"))
            .expect("no error")
            .is_none()
    );
    symlink(&dir.0, dir.path("link")).expect("symlink");
    assert!(StagingRoot::open(&dir.path("link")).is_err());
}

#[test]
fn safe_manifest_paths() {
    for (path, want) in [
        ("thermoctl.db", true),
        ("zigbee2mqtt/database.db", true),
        ("", false),
        ("/etc/passwd", false),
        ("..", false),
        ("../escape", false),
        ("a/../b", false),
        ("a/./b", false),
        ("a//b", false),
        (".", false),
        ("a/", false),
    ] {
        assert_eq!(is_safe_manifest_path(path), want, "{path}");
    }
}

#[test]
fn temp_files_are_unique_private_regular_files() {
    let dir = TempDir::new();
    let (_, one) = create_temp_in_dir(&dir.0).expect("temp");
    let (_, two) = create_temp_in_dir(&dir.0).expect("temp");
    assert_ne!(one, two);
    assert_eq!(one.parent(), Some(dir.0.as_path()));
    let meta = fs::symlink_metadata(&one).expect("stat");
    assert!(meta.is_file());
    assert_eq!(meta.permissions().mode() & 0o777, 0o600);
    let prepared: Vec<Prepared> = [one.clone(), two.clone()]
        .into_iter()
        .map(|temp| Prepared {
            temp,
            destination: dir.path("x"),
            sha256: String::new(),
        })
        .collect();
    cleanup_prepared(&prepared);
    assert!(!exists(one) && !exists(two));
}

#[test]
fn ownership_follows_the_destination_directory() {
    let dir = TempDir::new();
    let file = fs::File::create(dir.path("moved.db")).expect("create");
    apply_destination_ownership(&file, &dir.0).expect("apply");
    let (meta, parent) = (
        file.metadata().expect("stat"),
        fs::metadata(&dir.0).expect("stat"),
    );
    assert_eq!(meta.permissions().mode() & 0o777, 0o644);
    assert_eq!((meta.uid(), meta.gid()), (parent.uid(), parent.gid()));
}

/// A group other than the default one, so that a missing or swapped chown shows.
#[test]
fn ownership_takes_a_foreign_group_from_the_destination() {
    let dir = TempDir::new();
    let file = fs::File::create(dir.path("moved.db")).expect("create");
    let own = file.metadata().expect("stat").gid();
    let groups = std::process::Command::new("id").arg("-G").output();
    let groups = String::from_utf8(groups.expect("id").stdout).expect("text");
    let mut groups = groups.split_whitespace().map(|g| g.parse().expect("gid"));
    let Some(other) = groups.find(|g| *g != own) else {
        eprintln!("skipped: this user has only one group");
        return;
    };
    std::os::unix::fs::chown(&dir.0, None, Some(other)).expect("chown");
    if fs::metadata(&dir.0).expect("stat").gid() != other {
        eprintln!("skipped: this volume ignores ownership");
        return;
    }
    apply_destination_ownership(&file, &dir.0).expect("apply");
    assert_eq!(file.metadata().expect("stat").gid(), other);
}

#[test]
fn detail_of_errors_and_missing_status_directory() {
    let unsafe_error = Error::Unsafe(detail::HASH_MISMATCH);
    assert_eq!(detail_of(&unsafe_error, "x"), detail::HASH_MISMATCH);
    assert_eq!(detail_of(&Error::Io("boom".into()), "x"), "x");
    let dir = TempDir::new();
    let status = Status {
        backup_id: "",
        result: "failure",
        detail: "d",
        timestamp: 0,
    };
    assert!(write_status_file(&dir.path("no/status.json"), &status).is_err());
}

#[test]
fn unreadable_or_symlinked_manifest_is_present_and_broken() {
    let dir = TempDir::new();
    write(dir.path("elsewhere.json"), b"{}");
    symlink(dir.path("elsewhere.json"), dir.path("manifest.json")).expect("symlink");
    assert!(parse_manifest(&mut open_root(&dir.0)).is_err());
    fs::remove_file(dir.path("manifest.json")).expect("remove");
    write(dir.path("manifest.json"), b"{}");
    let none = fs::Permissions::from_mode(0o0);
    fs::set_permissions(dir.path("manifest.json"), none).expect("chmod");
    if fs::read(dir.path("manifest.json")).is_err() {
        assert!(parse_manifest(&mut open_root(&dir.0)).is_err());
    }
    let file = TempDir::new();
    write(file.path("plain"), b"x");
    assert!(!is_dir_no_symlink(&file.path("plain")).expect("no error"));
}

/// Behaviour of Go's encoding/json that the manifest reader keeps.
#[test]
fn manifest_decoding_follows_go() {
    let decode = |text: &str| decode_manifest(text.as_bytes());
    let m = decode(r#"{"BACKUP_ID":"a","Files":[{"PATH":"p","Size_Bytes":2,"ſha256":"h"}]}"#)
        .expect("case-insensitive keys");
    assert_eq!((m.backup_id.as_str(), m.files[0].size_bytes), ("a", 2));
    assert_eq!(m.files[0].sha256, "h");
    let m = decode(r#"{"backup_id":"a","backup_id":null}"#).expect("null keeps");
    assert_eq!(m.backup_id, "a");
    // A repeated array reuses the earlier elements.
    let m = decode(
        r#"{"files":[{"path":"a","sha256":"1"},{"path":"b"}],"files":[{"size_bytes":5}],"files":[{},{"sha256":"2"}]}"#,
    )
    .expect("merge");
    let got: Vec<_> = m
        .files
        .iter()
        .map(|f| (f.path.as_str(), f.size_bytes, f.sha256.as_str()))
        .collect();
    assert_eq!(got, [("a", 5, "1"), ("b", 0, "2")]);
    let m = decode(r#"{"files":[{"path":"a"}],"files":[],"files":[{}]}"#).expect("reset");
    assert_eq!(m.files[0].path, "");
    assert!(decode("null").expect("null document").files.is_empty());
    for bad in [
        "[]",
        "1",
        r#"{"backup_id":1}"#,
        r#"{"files":{}}"#,
        r#"{"files":[1]}"#,
        r#"{"files":[{"size_bytes":1.5}]}"#,
        r#"{"files":[{"size_bytes":9223372036854775808}]}"#,
        "{} x",
        "",
    ] {
        assert!(decode(bad).is_none(), "{bad}");
    }
    let m = decode_manifest(b"{\"backup_id\":\"a\xff\xfe\"}").expect("invalid UTF-8");
    assert_eq!(m.backup_id, "a\u{fffd}\u{fffd}");
}

#[test]
fn flags_follow_go() {
    let parse = |args: &[&str]| parse_flags(args.iter().map(Into::into));
    let c = parse(&[]).expect("defaults");
    assert_eq!(
        c.staging_dir,
        Path::new("/var/lib/thermoctl-agent/pending-restore")
    );
    assert_eq!(c.thermoctl_db, Path::new("/var/lib/thermoctl/thermoctl.db"));
    assert_eq!(c.zigbee2mqtt_dir, Path::new("/var/lib/zigbee2mqtt"));
    assert_eq!(
        c.status_file,
        Path::new("/var/lib/thermoctl-restore-mover/status.json")
    );
    assert_eq!(
        c.journal_file,
        Path::new("/var/lib/thermoctl-restore-mover/journal.json")
    );
    let c = parse(&["--staging-dir=a", "-journal-file", "b"]).expect("parse");
    assert!(c.staging_dir == Path::new("a") && c.journal_file == Path::new("b"));
    assert!(matches!(parse(&["-nonsense"]), Err(2)));
    assert!(matches!(parse(&["-status-file"]), Err(2)));
    assert!(matches!(parse(&["-h"]), Err(0)));
}

#[test]
fn manifest_contract() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../fixtures/watchdog/restore_manifest.json"
    );
    let doc: Value = serde_json::from_slice(&read(path)).expect("fixture");
    let cases = doc["cases"].as_array().expect("cases");
    assert!(!cases.is_empty());
    for case in cases {
        let text = case["input"]["manifest"].as_str().expect("manifest");
        let mut got = serde_json::json!({"parsed": true, "valid": false, "detail": null});
        match decode_manifest(text.as_bytes()) {
            None => got["parsed"] = false.into(),
            Some(m) => match validate_manifest_shape(&m) {
                Err(e) => got["detail"] = detail_of(&e, "").into(),
                Ok(()) => got["valid"] = true.into(),
            },
        }
        assert_eq!(got, case["expected"], "{}", case["name"]);
    }
}

/// main.go knows two details for a manifest it cannot read: too large, or malformed.
#[test]
fn manifest_swapped_during_a_run_is_reported_as_malformed() {
    for hard in [false, true] {
        let s = Setup::new();
        let (path, decoy) = (s.manifest_path(), s.dir.path("decoy"));
        fs::copy(&path, &decoy).expect("copy");
        set_post_lstat_hook(Some(Box::new(move || {
            fs::remove_file(&path).expect("remove");
            if hard {
                fs::hard_link(&decoy, &path).expect("link");
            } else {
                symlink(&decoy, &path).expect("symlink");
            }
        })));
        s.refused(detail::MANIFEST_MALFORMED);
        set_post_lstat_hook(None);
    }
}

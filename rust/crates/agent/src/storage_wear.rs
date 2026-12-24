//! Storage wear telemetry from sysfs (`agent/storage_wear.py`). Every read is
//! best effort: a missing or malformed value is absent, never an error.

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use fleet_protocol::heartbeat::{StorageMedium, StorageReport};
use regex::Regex;

use crate::pytext;

const SECTOR_BYTES: u64 = 512;
const SECTORS_WRITTEN_FIELD: usize = 6;

static EXTCSD_LINE: LazyLock<Option<Regex>> =
    LazyLock::new(|| Regex::new(r"\[(EXT_CSD_[A-Z_]+)\]:\s*0x([0-9a-fA-F]{2})\b").ok());

#[derive(Debug, Clone, Copy, Default)]
struct Wear {
    life_time_a: Option<u8>,
    life_time_b: Option<u8>,
    pre_eol: Option<u8>,
}

/// JEDEC levels 0x01..0x0B; 0x00 is "not defined", 0x0C and up are reserved.
fn life_time(value: Option<i64>) -> Option<u8> {
    level(value, 11)
}

fn pre_eol(value: Option<i64>) -> Option<u8> {
    level(value, 3)
}

fn level(value: Option<i64>, last: u8) -> Option<u8> {
    u8::try_from(value?)
        .ok()
        .filter(|level| (1..=last).contains(level))
}

/// ASCII with every other byte replaced, like Python's `errors="replace"`.
fn read(path: &Path) -> Option<String> {
    let bytes = fs::read(path).ok()?;
    Some(
        bytes
            .into_iter()
            .map(|byte| {
                if byte.is_ascii() {
                    char::from(byte)
                } else {
                    char::REPLACEMENT_CHARACTER
                }
            })
            .collect(),
    )
}

fn words(text: &str) -> Vec<&str> {
    text.split(pytext::is_space)
        .filter(|word| !word.is_empty())
        .collect()
}

/// `int(word, 16)`; a value too large for `i64` is no level anyway.
fn hex(word: &str) -> Option<i64> {
    let (negative, rest) = match word.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, word.strip_prefix('+').unwrap_or(word)),
    };
    let digits = match rest.strip_prefix("0x").or_else(|| rest.strip_prefix("0X")) {
        Some(digits) => digits.strip_prefix('_').unwrap_or(digits),
        None => rest,
    };
    let sound = digits
        .split('_')
        .all(|group| !group.is_empty() && group.bytes().all(|b| b.is_ascii_hexdigit()));
    if !sound {
        return None;
    }
    let value = i64::from_str_radix(&digits.replace('_', ""), 16).unwrap_or(i64::MAX);
    Some(if negative { -value } else { value })
}

fn hex_values(text: Option<String>, count: usize) -> Option<Vec<i64>> {
    let text = text?;
    let parts = words(&text);
    if parts.len() != count {
        return None;
    }
    parts.into_iter().map(hex).collect()
}

fn non_negative(text: Option<String>, field: usize) -> Option<u64> {
    let text = text?;
    let word = *words(&text).get(field)?;
    word.bytes()
        .all(|b| b.is_ascii_digit())
        .then(|| word.parse().ok())?
}

fn parse_extcsd(text: &str) -> Wear {
    let register = |name: &str| {
        let pattern = EXTCSD_LINE.as_ref()?;
        let found = pattern
            .captures_iter(text)
            .filter(|found| &found[1] == name)
            .last()?;
        i64::from_str_radix(&found[2], 16).ok()
    };
    Wear {
        life_time_a: life_time(register("EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_A")),
        life_time_b: life_time(register("EXT_CSD_DEVICE_LIFE_TIME_EST_TYP_B")),
        pre_eol: pre_eol(register("EXT_CSD_PRE_EOL_INFO")),
    }
}

fn sysfs_wear(device: &Path) -> Wear {
    let times = hex_values(read(&device.join("life_time")), 2);
    let eol = hex_values(read(&device.join("pre_eol_info")), 1);
    Wear {
        life_time_a: life_time(times.as_ref().and_then(|t| t.first().copied())),
        life_time_b: life_time(times.as_ref().and_then(|t| t.get(1).copied())),
        pre_eol: pre_eol(eol.and_then(|e| e.first().copied())),
    }
}

fn entries(directory: &Path) -> Option<Vec<PathBuf>> {
    let mut paths: Vec<PathBuf> = fs::read_dir(directory)
        .ok()?
        .filter_map(|entry| Some(entry.ok()?.path()))
        .collect();
    paths.sort();
    Some(paths)
}

fn name(path: &Path) -> &str {
    path.file_name().and_then(|n| n.to_str()).unwrap_or("")
}

fn fs_errors(sys_root: &Path, device: &str) -> Option<u64> {
    let prefix = format!("{device}p");
    let known: Vec<u64> = entries(&sys_root.join("fs/ext4"))?
        .iter()
        .filter(|partition| name(partition).starts_with(&prefix))
        .filter_map(|partition| non_negative(read(&partition.join("errors_count")), 0))
        .collect();
    (!known.is_empty()).then(|| known.into_iter().fold(0, u64::saturating_add))
}

/// The first eMMC, else the first SD card.
fn mmc_device(sys_root: &Path) -> Option<(PathBuf, StorageMedium)> {
    let mut sd = None;
    for block in entries(&sys_root.join("block"))? {
        let is_mmc = name(&block)
            .strip_prefix("mmcblk")
            .is_some_and(|number| !number.is_empty() && number.bytes().all(|b| b.is_ascii_digit()));
        if !is_mmc {
            continue;
        }
        let card = read(&block.join("device/type"));
        match card.as_deref().map(pytext::strip) {
            Some("MMC") => return Some((block, StorageMedium::Emmc)),
            Some("SD") => {
                sd.get_or_insert((block, StorageMedium::Sd));
            }
            _ => {}
        }
    }
    sd
}

fn percent(part: u64, whole: u64) -> Option<u8> {
    (whole > 0).then(|| {
        let share = (part as f64 * 100.0 / whole as f64).round_ties_even();
        share.clamp(0.0, 100.0) as u8
    })
}

fn free_percent(path: &Path) -> Option<u8> {
    let found = rustix::fs::statvfs(path).ok()?;
    percent(found.f_bavail, found.f_blocks)
}

/// The summed size of the files below `path`. Linked directories are not
/// entered.
fn tree_size(path: &Path) -> Option<u64> {
    if !path.is_dir() {
        return None;
    }
    let mut total: u64 = 0;
    let mut pending = vec![path.to_path_buf()];
    while let Some(directory) = pending.pop() {
        let Ok(found) = fs::read_dir(directory) else {
            continue;
        };
        for entry in found.filter_map(Result::ok) {
            if entry.file_type().is_ok_and(|kind| kind.is_dir()) {
                pending.push(entry.path());
            } else if let Ok(target) = fs::metadata(entry.path())
                && target.is_file()
            {
                total = total.saturating_add(target.len());
            }
        }
    }
    Some(total)
}

/// The `storage` field of the heartbeat. `extcsd` is captured
/// `mmc extcsd read` output, used only where sysfs has nothing.
pub fn read_storage_report(
    sys_root: &Path,
    extcsd: Option<&str>,
    data_path: Option<&Path>,
    staging_path: Option<&Path>,
) -> StorageReport {
    let mut report = StorageReport {
        medium: StorageMedium::Other,
        life_time_a: None,
        life_time_b: None,
        pre_eol: None,
        written_bytes_since_boot: None,
        fs_errors: None,
        data_free_percent: data_path.and_then(free_percent),
        staging_used_bytes: staging_path.and_then(tree_size),
    };
    let Some((block, medium)) = mmc_device(sys_root) else {
        return report;
    };
    report.medium = medium;
    report.written_bytes_since_boot =
        non_negative(read(&block.join("stat")), SECTORS_WRITTEN_FIELD)
            .and_then(|sectors| sectors.checked_mul(SECTOR_BYTES));
    report.fs_errors = fs_errors(sys_root, name(&block));
    if report.medium == StorageMedium::Emmc {
        let wear = sysfs_wear(&block.join("device"));
        let captured = extcsd.map(parse_extcsd).unwrap_or_default();
        report.life_time_a = wear.life_time_a.or(captured.life_time_a);
        report.life_time_b = wear.life_time_b.or(captured.life_time_b);
        report.pre_eol = wear.pre_eol.or(captured.pre_eol);
    }
    report
}

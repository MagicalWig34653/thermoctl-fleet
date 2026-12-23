//! The two status LEDs through the kernel LED class driver: plain sysfs writes.

use crate::inputs::go_error;
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

#[derive(Debug, PartialEq, Clone, Copy)]
pub enum Pattern {
    Off,
    SteadyOn,
    SlowBlink,
    FastBlink,
    /// Approximated with the `timer` trigger: a short pulse and a long pause.
    TwoShortBlinks,
}

/// A missing brightness file (no Raspberry Pi, no overlay) is not an error.
pub fn led_present(brightness: &Path) -> bool {
    std::fs::metadata(brightness).is_ok()
}

fn write(path: &Path, value: &str, step: &str) -> Result<(), String> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true).mode(0o644);
    let fail = |verb: &str, e: std::io::Error| {
        let (path, e) = (path.display(), go_error(&e));
        format!("ledsysfs: {step}: {verb} {path}: {e}")
    };
    let mut file = options.open(path).map_err(|e| fail("open", e))?;
    file.write_all(format!("{value}\n").as_bytes())
        .map_err(|e| fail("write", e))
}

pub fn apply_pattern(brightness: &Path, pattern: Pattern) -> Result<(), String> {
    if !led_present(brightness) {
        return Ok(());
    }
    let dir = brightness.parent().unwrap_or(Path::new("."));
    let trigger = dir.join("trigger");
    // The trigger first: delay_on/delay_off only exist once "timer" is selected.
    let steady = |value: &str| {
        write(&trigger, "none", "clearing trigger")?;
        write(brightness, value, "setting brightness")
    };
    let timer = |on: &str, off: &str| {
        write(&trigger, "timer", "setting trigger")?;
        write(&dir.join("delay_on"), on, "setting delay_on")?;
        write(&dir.join("delay_off"), off, "setting delay_off")
    };
    match pattern {
        Pattern::Off => steady("0"),
        Pattern::SteadyOn => steady("1"),
        Pattern::SlowBlink => timer("500", "500"),
        Pattern::FastBlink => timer("100", "100"),
        Pattern::TwoShortBlinks => timer("100", "700"),
    }
}

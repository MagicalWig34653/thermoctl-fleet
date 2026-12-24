"""The Python HTTP tests that run against the Rust server (`forward.py`), and
the ones among them that cannot pass in this setup.

    python rust/crates/server/tests/parity/forwarded.py [pytest options]

`test_fleet_maintenance.py`, `test_external_instances_e2e.py` and
`test_external_backups_e2e.py` are left out: the maintenance endpoints and the
external API are not ported (rust/README.md).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

FILES = [
    f"tests/test_{name}.py"
    for name in (
        "control_stalled", "device_registration", "device_registration_v1",
        "fault_battery_alarms", "fleet", "fleet_backups", "fleet_desired_state",
        "fleet_diagnostic_bundle", "fleet_restore", "fleet_storage_wear_storage",
        "hardening", "system_alarms", "token_rotation", "zigbee_topology_e2e",
    )
]

HEADER = "the HTTP client refuses to send this header"
PATCHED = "patches Python internals, which the Rust server does not run"
ENVIRONMENT = "changes the environment while the server runs; Rust reads it at start"

_FLEET = "tests/test_fleet.py::"
_GARBAGE = _FLEET + "test_commands_stream_wait_0_garbage_last_event_id_is_treated_as_0"
_EPOCH = "deadbeefdeadbeefdeadbeefdeadbeef.1"

# Strict: one of these passing turns the run red, so the list cannot go stale.
EXPECTED_FAILURES = {
    _FLEET + "test_heartbeat_with_an_empty_token_is_401": HEADER,
    _GARBAGE + rf"[{_EPOCH}\r\nX-Injected: yes]": HEADER,
    _GARBAGE + rf"[{_EPOCH}\n]": HEADER,
    _FLEET + "test_commands_stream_wait_0_current_epoch_with_a_trailing_newline_is_treated_as_0":
        HEADER,
    **{
        f"tests/test_{module}.py::{test}": reason
        for module in ("fleet_backups", "fleet_diagnostic_bundle")
        for test, reason in (
            ("test_an_oversized_content_length_is_rejected_before_reading_any_body", PATCHED),
            ("test_a_malformed_content_length_does_not_crash_and_the_streaming_cap_still_applies",
             HEADER),
            ("test_a_body_with_no_content_length_that_exceeds_the_cap_is_rejected_while_streaming",
             PATCHED),
        )
    },
    "tests/test_fleet_backups.py::"
    "test_upload_that_fails_the_database_write_removes_the_orphaned_blob": PATCHED,
    "tests/test_hardening.py::test_body_cap_is_configurable": ENVIRONMENT,
    "tests/test_fleet_storage_wear_storage.py::"
    "test_a_failing_wear_update_never_fails_the_heartbeat": PATCHED,
}

# Not run: the outcome depends on timing, so it cannot be a strict failure.
SKIPPED = {
    "tests/test_system_alarms.py::test_end_to_end_over_http_and_mail": (
        "the server runs its jobs once at start (a TestClient runs none) and can raise "
        "an absence alarm before the test's first heartbeat"
    ),
}


def main() -> int:
    repository = Path(__file__).resolve().parents[5]
    environment = dict(os.environ, FORWARDED_LIST_COMPLETE="1")
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(Path(__file__).parent), environment.get("PYTHONPATH")])
    )
    command = [sys.executable, "-m", "pytest", "-p", "forward", "--no-cov", *FILES, *sys.argv[1:]]
    return subprocess.call(command, cwd=repository, env=environment)


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env bash
# Differential test: the Go programs (the reference) and the Rust ports run on the same
# generated directories with a fake container runtime; exit codes, runtime calls and files
# are compared. The SIGKILL part traces system calls and needs Linux on x86_64.
# Needs go, cargo and python3. Usage: rust/check_go_parity.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
trap 'chmod -R u+w "$work"; rm -rf "$work"' EXIT

echo "Building the Go programs ..."
mkdir "$work/go" "$work/run"
for program in .:thermoctl-watchdog ./cmd/thermoctl-leds:thermoctl-leds \
    ./cmd/thermoctl-restore-mover:thermoctl-restore-mover; do
    (cd "$here/../watchdog" && CGO_ENABLED=0 go build -o "$work/go/${program#*:}" "${program%:*}")
done

echo "Building the Rust programs ..."
(cd "$here" && cargo build --locked --release \
    -p fleet-watchdog -p fleet-leds -p fleet-restore-mover)

target="${CARGO_TARGET_DIR:-$here/target}"
python3 -I "$here/parity/parity.py" "$work/go" "$target/release" "$work/run"

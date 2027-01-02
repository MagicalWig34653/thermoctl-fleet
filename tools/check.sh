#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# The checks of the job `check` in ci.yml for the active Python environment. GitHub and a machine
# of the owner (tools/outside_proof.py) run this same file.
#   tools/check.sh REPORT.xml
set -eu
# The faster way to measure coverage, which Python 3.14 uses anyway.
export COVERAGE_CORE=sysmon
ruff check .
# watchdog/ has been a Go module since section 18.3, not part of this
# Python check -- its own CI track in go.yml (section 18.3, "the
# existing Python track stays as it is").
mypy protocol fleet agent tools
# Includes tests/test_watchdog_contract.py (the Python side of the
# contract, section 18.3) and tests/test_image_config.py (section 19).
pytest -v -n auto --junitxml="$1"
python tools/outside_proof.py summary "$1"

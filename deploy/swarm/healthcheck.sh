#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=lib.sh
source "$(dirname "$0")/lib.sh"

load_settings
healthy_task || fail "$service: kein gesunder Fleet-Task."
echo "$service: gesund mit $(service_image)."

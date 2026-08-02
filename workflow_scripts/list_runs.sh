#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized

if [[ -n "$TARGET_RUN_ID" ]]; then
    openfoam-team runs --case "$CASE_DIR" --run-id "$TARGET_RUN_ID"
else
    openfoam-team runs --case "$CASE_DIR"
fi

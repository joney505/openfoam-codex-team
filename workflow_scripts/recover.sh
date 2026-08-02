#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
require_initialized
openfoam-team recover --case "$CASE_DIR"

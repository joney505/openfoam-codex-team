#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
require_initialized

printf '正在重新启用算例工作流: %s\n' "$CASE_DIR"
openfoam-team resume --case "$CASE_DIR"

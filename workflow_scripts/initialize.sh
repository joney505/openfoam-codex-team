#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
initialize_workflow
printf '初始化/配置更新完成: %s\n' "$CASE_DIR"

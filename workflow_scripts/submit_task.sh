#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
ensure_initialized
printf '正在提交首次任务文件: %s\n' "$(resolve_script_file "$TASK_REQUEST_FILE")"
submit_request_file "$TASK_REQUEST_FILE"

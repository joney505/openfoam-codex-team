#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized

run_id=$TARGET_RUN_ID
if [[ -z "$run_id" ]]; then
    run_id=$(latest_active_run_id)
fi
[[ -n "$run_id" ]] || die "当前没有 queued/running/stop_requested 计算。"

printf '正在请求停止 run: %s\n' "$run_id"
openfoam-team stop --case "$CASE_DIR" --run-id "$run_id"

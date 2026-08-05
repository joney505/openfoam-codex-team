#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
ensure_initialized

active_run_id=$(latest_active_run_id)
if [[ -n "$active_run_id" && "$ALLOW_ADJUSTMENT_DURING_ACTIVE_RUN" != "true" ]]; then
    die "存在活动计算 $active_run_id。请先执行 ./stop_run.sh，或明确修改共享配置中的并发授权。"
fi

printf '正在提交调整文件: %s\n' "$(resolve_script_file "$ADJUSTMENT_REQUEST_FILE")"
submit_request_file "$ADJUSTMENT_REQUEST_FILE" adjustment

#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized

files=(
    "$CASE_DIR/task/history.md"
    "$CASE_DIR/task/reader_report.md"
    "$CASE_DIR/task/events.jsonl"
    "$CASE_DIR/task/runs.jsonl"
)
log_path=$(latest_log_path)
if [[ -n "$log_path" && -f "$CASE_DIR/$log_path" ]]; then
    files+=("$CASE_DIR/$log_path")
fi
submission_log_path=$(latest_submission_log_path)
if [[ -n "$submission_log_path" && -f "$CASE_DIR/$submission_log_path" ]]; then
    files+=("$CASE_DIR/$submission_log_path")
fi

printf '持续监控 %s；按 Ctrl-C 退出监控，不会停止计算。\n' "$CASE_DIR"
tail -n "$TAIL_LINES" -F "${files[@]}"

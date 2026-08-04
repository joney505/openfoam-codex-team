#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized

printf '=== 工作流配置 ===\n'
openfoam-team status --case "$CASE_DIR"
printf '\n=== 计算运行 ===\n'
openfoam-team runs --case "$CASE_DIR"
printf '\n=== Agent 提交任务 ===\n'
openfoam-team submissions --case "$CASE_DIR"
printf '\n=== 最近 history.md ===\n'
tail -n "$TAIL_LINES" "$CASE_DIR/task/history.md"
printf '\n=== 最近 reader_report.md ===\n'
if [[ -f "$CASE_DIR/task/reader_report.md" ]]; then
    tail -n "$TAIL_LINES" "$CASE_DIR/task/reader_report.md"
else
    printf '尚无 reader 报告。\n'
fi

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

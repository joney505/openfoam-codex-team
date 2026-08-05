#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized

while true; do
    printf '\033[2J\033[H'
    openfoam-team agent-status --case "$CASE_DIR"
    printf '\n每 2 秒刷新；按 Ctrl-C 退出显示，不会停止 Agent 或计算。\n'
    sleep 2
done

#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized

printf '正在暂停算例工作流并关闭其全部后台进程: %s\n' "$CASE_DIR"
openfoam-team shutdown --case "$CASE_DIR" --grace-seconds 15
printf '计算结果和日志均已保留。重新启用请执行 ./resume_workflow.sh。\n'

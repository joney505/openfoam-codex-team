#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment

printf 'PROJECT_DIR=%s\n' "$PROJECT_DIR"
printf 'CASE_DIR=%s\n' "$CASE_DIR"
printf 'RUN_SCRIPT=%s\n' "$RUN_SCRIPT"
printf 'PYTHON_ENV_MODE=%s\n' "$PYTHON_ENV_MODE"
printf 'VIRTUAL_ENV=%s\n' "${VIRTUAL_ENV:-<not-active>}"
printf 'Python command: %s (%s)\n' "$PYTHON_COMMAND" "$(command -v "$PYTHON_COMMAND")"
printf 'Python version: '
"$PYTHON_COMMAND" --version
printf 'Codex: '
codex --version
printf 'OpenFOAM: %s (%s)\n' "$WM_PROJECT_VERSION" "$WM_PROJECT_DIR"
printf 'openfoam-team: %s\n' "$(command -v openfoam-team)"

if [[ -f "$CASE_DIR/task/workflow.json" ]]; then
    require_workflow_contract
    printf '\n工作流已初始化：\n'
    openfoam-team status --case "$CASE_DIR"
else
    printf '\n工作流尚未初始化；执行 ./initialize.sh。\n'
fi

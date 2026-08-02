#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment

printf 'PROJECT_DIR=%s\n' "$PROJECT_DIR"
printf 'CASE_DIR=%s\n' "$CASE_DIR"
printf 'VIRTUAL_ENV=%s\n' "$VIRTUAL_ENV"
printf 'Python: '
python --version
printf 'Codex: '
codex --version
printf 'OpenFOAM: %s (%s)\n' "$WM_PROJECT_VERSION" "$WM_PROJECT_DIR"
printf 'openfoam-team: %s\n' "$(command -v openfoam-team)"

if [[ -f "$CASE_DIR/task/workflow.json" ]]; then
    printf '\n工作流已初始化：\n'
    openfoam-team status --case "$CASE_DIR"
else
    printf '\n工作流尚未初始化；执行 ./initialize.sh。\n'
fi

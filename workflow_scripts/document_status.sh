#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
# 直接查询，不调用恢复或初始化逻辑；目录来自本脚本配置。
args=(document-status --case "$CASE_DIR")
for directory in "${READER_DIRECTORIES[@]}"; do
    args+=(--reader-dir "$directory")
done
openfoam-team "${args[@]}"

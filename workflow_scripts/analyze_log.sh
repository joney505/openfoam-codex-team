#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
require_initialized

# ANALYZER_LOG_FILE 留空时自动选择 log/ 中最新的可解析 OpenFOAM 求解日志。
# 显式指定时使用算例内路径，例如：
#   ANALYZER_LOG_FILE="log/run-<run_id>.log"  # watcher 托管运行
#   ANALYZER_LOG_FILE="log/run-direct.log"    # 人工直接执行 run_case.sh
#   ANALYZER_LOG_FILE="log/reactingFoam-resume.log"
# 路径必须位于当前 CASE_DIR/log/ 内，符号链接和算例外文件会被拒绝。
args=(
    analyze-log
    --case "$CASE_DIR"
    --request "$ANALYZER_LOG_REQUEST"
    --target-steps "$ANALYZER_EVIDENCE_TARGET_STEPS"
    --batch-scan-mb "$ANALYZER_EVIDENCE_BATCH_SCAN_MB"
    --total-scan-mb "$ANALYZER_EVIDENCE_TOTAL_SCAN_MB"
    --max-seconds "$ANALYZER_EVIDENCE_MAX_SECONDS"
)

[[ -z "$ANALYZER_LOG_FILE" ]] || args+=(--log-file "$ANALYZER_LOG_FILE")
[[ -z "$MODEL" ]] || args+=(--model "$MODEL")

openfoam-team "${args[@]}"

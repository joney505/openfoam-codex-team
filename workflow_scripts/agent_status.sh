#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

# A read-only query does not require Codex/OpenFOAM or submission contracts.
[[ "$CASE_DIR" == /* && -d "$CASE_DIR" ]] || die "算例目录无效: $CASE_DIR"
[[ -f "$CASE_DIR/task/workflow.json" ]] || die "算例未初始化: $CASE_DIR"
command -v openfoam-team >/dev/null || die "环境中找不到命令: openfoam-team"

openfoam-team agent-status --case "$CASE_DIR"

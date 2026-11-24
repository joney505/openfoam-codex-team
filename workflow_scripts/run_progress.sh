#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

command -v openfoam-team >/dev/null || die "环境中找不到命令: openfoam-team"

options=(--case "$CASE_DIR")
if [[ -n "$TARGET_RUN_ID" ]]; then
    options+=(--run-id "$TARGET_RUN_ID")
fi
exec openfoam-team run-progress "${options[@]}" "$@"

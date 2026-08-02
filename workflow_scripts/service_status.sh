#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_initialized
command -v systemctl >/dev/null || die "当前系统找不到 systemctl。"
shopt -s nullglob
timers=("$CASE_DIR"/task/openfoam-team-recover-*.timer)
(( ${#timers[@]} == 1 )) || die "未找到唯一的恢复 timer；先执行 ./install_recovery_service.sh。"
systemctl --user status "$(basename "${timers[0]}")" --no-pager

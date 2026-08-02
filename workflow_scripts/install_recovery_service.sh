#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
require_initialized
command -v systemctl >/dev/null || die "当前系统找不到 systemctl。"

openfoam-team make-service --case "$CASE_DIR"
shopt -s nullglob
services=("$CASE_DIR"/task/openfoam-team-recover-*.service)
timers=("$CASE_DIR"/task/openfoam-team-recover-*.timer)
(( ${#services[@]} == 1 && ${#timers[@]} == 1 )) || \
    die "未找到唯一的恢复 service/timer。"

systemctl --user link "${services[0]}"
systemctl --user link "${timers[0]}"
systemctl --user daemon-reload
timer_unit=$(basename "${timers[0]}")
systemctl --user enable --now "$timer_unit"
systemctl --user status "$timer_unit" --no-pager

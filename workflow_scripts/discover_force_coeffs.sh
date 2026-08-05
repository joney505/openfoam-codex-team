#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
require_initialized

[[ "$FORCE_COEFFS_AUTO_DISCOVER" == "true" ]] || \
    die "自动发现未授权；请在 workflow.local.conf 设置 FORCE_COEFFS_AUTO_DISCOVER=true。"

args=(
    force-coeffs-discover
    --case "$CASE_DIR"
    --force-write-interval "$FORCE_COEFFS_WRITE_INTERVAL"
)
[[ "$FORCE_COEFFS_CONFIGURE" != "true" ]] || args+=(--configure)
[[ -z "$MODEL" ]] || args+=(--model "$MODEL")
for patch in "${FORCE_COEFFS_PATCHES[@]}"; do
    args+=(--force-patch "$patch")
done
[[ -z "$FORCE_COEFFS_RHO_INF" ]] || args+=(--force-rho-inf "$FORCE_COEFFS_RHO_INF")
[[ -z "$FORCE_COEFFS_U_INF" ]] || args+=(--force-u-inf "$FORCE_COEFFS_U_INF")
[[ -z "$FORCE_COEFFS_AREA_REF" ]] || args+=(--force-area-ref "$FORCE_COEFFS_AREA_REF")
[[ -z "$FORCE_COEFFS_LENGTH_REF" ]] || args+=(--force-length-ref "$FORCE_COEFFS_LENGTH_REF")
[[ ${#FORCE_COEFFS_CENTER[@]} -eq 0 ]] || args+=(--force-center "${FORCE_COEFFS_CENTER[@]}")
[[ ${#FORCE_COEFFS_LIFT_DIR[@]} -eq 0 ]] || args+=(--force-lift-dir "${FORCE_COEFFS_LIFT_DIR[@]}")
[[ ${#FORCE_COEFFS_DRAG_DIR[@]} -eq 0 ]] || args+=(--force-drag-dir "${FORCE_COEFFS_DRAG_DIR[@]}")
[[ ${#FORCE_COEFFS_PITCH_AXIS[@]} -eq 0 ]] || args+=(--force-pitch-axis "${FORCE_COEFFS_PITCH_AXIS[@]}")

openfoam-team "${args[@]}"

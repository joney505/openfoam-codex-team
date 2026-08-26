#!/usr/bin/env bash
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/_common.sh"

validate_config
require_active_environment
load_openfoam_environment
require_initialized

# 人类固定时间步控制值时，只修改同目录 workflow.local.conf 中的以下位置：
#   TIMESTEP_FIXED_MAX_CO="0.5"      # 固定最大 Courant 数，同时保持 DELTA_T 为空
#   TIMESTEP_FIXED_DELTA_T="0.0001" # 固定 deltaT，同时保持 MAX_CO 为空
# 两项不能同时填写；全部留空时由 analyzer 根据日志提出建议。
# 文献明确给出时间步时默认锁定；只有明确强制绕过时才将
# TIMESTEP_FORCE_REFERENCE_OVERRIDE=true，并且仍只填写上面一个固定值。

args=(
    timestep-review
    --case "$CASE_DIR"
    --window-steps "$TIMESTEP_WINDOW_STEPS"
    --min-max-co "$TIMESTEP_MIN_MAX_CO"
    --max-max-co "$TIMESTEP_MAX_MAX_CO"
    --max-increase-factor "$TIMESTEP_MAX_INCREASE_FACTOR"
    --verify-steps "$TIMESTEP_VERIFY_STEPS"
    --verify-timeout "$TIMESTEP_VERIFY_TIMEOUT"
)

[[ -z "$TARGET_RUN_ID" ]] || args+=(--run-id "$TARGET_RUN_ID")
[[ "$TIMESTEP_APPLY" != "true" ]] || args+=(--apply)
[[ -z "$TIMESTEP_FIXED_MAX_CO" ]] || \
    args+=(--fixed-max-co "$TIMESTEP_FIXED_MAX_CO")
[[ -z "$TIMESTEP_FIXED_DELTA_T" ]] || \
    args+=(--fixed-delta-t "$TIMESTEP_FIXED_DELTA_T")
[[ "$TIMESTEP_AUTO_VERIFY" == "true" ]] || args+=(--no-auto-verify)
[[ "$TIMESTEP_AUTO_ROLLBACK" == "true" ]] || args+=(--no-auto-rollback)
[[ "$TIMESTEP_FORCE_REFERENCE_OVERRIDE" != "true" ]] || \
    args+=(--force-reference-override)
[[ -z "$MODEL" ]] || args+=(--model "$MODEL")
if [[ "$FORCE_COEFFS_REVIEW" == "true" ]]; then
    args+=(--review-force-coeffs)
    args+=(--force-write-interval "$FORCE_COEFFS_WRITE_INTERVAL")
    args+=(--force-window-samples "$FORCE_COEFFS_WINDOW_SAMPLES")
    [[ -z "$FORCE_COEFFS_U_INF" ]] || args+=(--force-u-inf "$FORCE_COEFFS_U_INF")
    [[ -z "$FORCE_COEFFS_LENGTH_REF" ]] || \
        args+=(--force-length-ref "$FORCE_COEFFS_LENGTH_REF")
fi
if [[ "$FORCE_COEFFS_CONFIGURE" == "true" ]]; then
    args+=(--configure-force-coeffs)
    for patch in "${FORCE_COEFFS_PATCHES[@]}"; do
        args+=(--force-patch "$patch")
    done
    args+=(--force-rho-inf "$FORCE_COEFFS_RHO_INF")
    args+=(--force-u-inf "$FORCE_COEFFS_U_INF")
    args+=(--force-area-ref "$FORCE_COEFFS_AREA_REF")
    args+=(--force-length-ref "$FORCE_COEFFS_LENGTH_REF")
    args+=(--force-center "${FORCE_COEFFS_CENTER[@]}")
    args+=(--force-lift-dir "${FORCE_COEFFS_LIFT_DIR[@]}")
    args+=(--force-drag-dir "${FORCE_COEFFS_DRAG_DIR[@]}")
    args+=(--force-pitch-axis "${FORCE_COEFFS_PITCH_AXIS[@]}")
fi

openfoam-team "${args[@]}"

#!/usr/bin/env bash
set -Eeuo pipefail

WORKFLOW_SCRIPTS_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKFLOW_DEFAULT_CONFIG="${WORKFLOW_DEFAULT_CONFIG:-$WORKFLOW_SCRIPTS_DIR/workflow.conf}"
if [[ -z "${WORKFLOW_CONFIG:-}" ]]; then
    if [[ -f "$WORKFLOW_SCRIPTS_DIR/workflow.local.conf" ]]; then
        WORKFLOW_CONFIG="$WORKFLOW_SCRIPTS_DIR/workflow.local.conf"
    else
        WORKFLOW_CONFIG="$WORKFLOW_DEFAULT_CONFIG"
    fi
fi

if [[ ! -f "$WORKFLOW_DEFAULT_CONFIG" ]]; then
    printf '找不到默认配置: %s\n' "$WORKFLOW_DEFAULT_CONFIG" >&2
    exit 2
fi
if [[ ! -f "$WORKFLOW_CONFIG" ]]; then
    printf '找不到本机/指定配置: %s\n' "$WORKFLOW_CONFIG" >&2
    exit 2
fi

# 默认配置提供完整键集合；本机或显式配置只覆盖需要定制的值。
# shellcheck disable=SC1090
source "$WORKFLOW_DEFAULT_CONFIG"
if [[ "$WORKFLOW_CONFIG" != "$WORKFLOW_DEFAULT_CONFIG" ]]; then
    # shellcheck disable=SC1090
    source "$WORKFLOW_CONFIG"
fi

# Backward-compatible defaults for explicitly supplied legacy configurations.
: "${PYTHON_ENV_MODE:=venv}"
: "${PYTHON_COMMAND:=python3}"
: "${EXPECTED_VIRTUAL_ENV:=}"
: "${WORKFLOW_LOG_MAX_FILES:=120}"
: "${WORKFLOW_LOG_MAX_MB:=1024}"
: "${ANALYZER_EVIDENCE_TARGET_STEPS:=200}"
: "${ANALYZER_EVIDENCE_BATCH_SCAN_MB:=256}"
: "${ANALYZER_EVIDENCE_TOTAL_SCAN_MB:=16384}"
: "${ANALYZER_EVIDENCE_MAX_SECONDS:=900}"
: "${CODEX_RETRY_MAX_ATTEMPTS:=3}"
: "${CODEX_RETRY_INITIAL_DELAY:=15}"
: "${CODEX_RETRY_MAX_DELAY:=60}"
: "${CODEX_RETRY_MAX_TOTAL_SECONDS:=180}"
: "${AGENT_TIMEOUT_SECONDS:=1800}"
: "${MINERU_ENABLED:=true}"
: "${MINERU_MCP_URL:=http://127.0.0.1:8001/mcp}"
: "${MINERU_OUTPUT_DIR:=papers/mineru_output}"
: "${MINERU_RETRY_MAX_ATTEMPTS:=3}"
: "${MINERU_RETRY_INITIAL_DELAY:=5}"
: "${MINERU_RETRY_MAX_DELAY:=30}"
: "${MINERU_RETRY_MAX_TOTAL_SECONDS:=90}"
: "${MINERU_FALLBACK_ENABLED:=true}"
: "${MINERU_ALLOW_URL:=false}"
: "${MINERU_MAX_FILE_MB:=512}"
: "${MINERU_MAX_BATCH_FILES:=20}"
: "${ANALYZER_LOG_FILE:=}"
: "${ANALYZER_LOG_REQUEST:=分析数值稳定性、收敛、连续性与守恒、计算成本、终止状态，以及可用的湍流和拉格朗日颗粒指标。}"
declare -p RUNNER_SCRIPTS >/dev/null 2>&1 || RUNNER_SCRIPTS=()
declare -p READER_DIRECTORIES >/dev/null 2>&1 || READER_DIRECTORIES=()
if [[ -z "${RUN_SCRIPT+x}" ]]; then
    RUN_SCRIPT="${RUNNER_SCRIPTS[0]:-run_case.sh}"
fi
: "${MESH_SCRIPT:=validate_mesh.sh}"
: "${CLEAN_SCRIPT:=clean_case.sh}"
: "${READER_ENABLED:=false}"
: "${ADJUSTMENT_TARGET_AGENT:=auto}"
: "${CASE_COLLECTION_DIR:=}"
: "${USE_PARALLEL_PROFILE:=false}"
: "${PARALLEL_PROFILE_FILE:=$WORKFLOW_SCRIPTS_DIR/performance_profile/parallel_profile.json}"
: "${PARALLEL_BENCHMARK_CELLS:=1000000}"
: "${PARALLEL_BENCHMARK_ITERATIONS:=100}"
: "${PARALLEL_BENCHMARK_REPETITIONS:=3}"
: "${PARALLEL_BENCHMARK_CORE_WEIGHTS:=true}"
: "${PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS:=20}"
: "${PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS:=2}"
: "${PARALLEL_BENCHMARK_MAX_RANKS:=0}"
: "${CODER_MODE:=auto}"
: "${SOLVER_ARTIFACT_ID:=}"
: "${TIMESTEP_APPLY:=false}"
: "${TIMESTEP_FIXED_MAX_CO:=}"
: "${TIMESTEP_FIXED_DELTA_T:=}"
: "${TIMESTEP_FORCE_REFERENCE_OVERRIDE:=false}"
: "${RECONSTRUCT_POLICY:=latest}"
: "${TIMESTEP_WINDOW_STEPS:=200}"
: "${TIMESTEP_MIN_MAX_CO:=0.05}"
: "${TIMESTEP_MAX_MAX_CO:=0.8}"
: "${TIMESTEP_MAX_INCREASE_FACTOR:=1.2}"
: "${TIMESTEP_VERIFY_STEPS:=50}"
: "${TIMESTEP_VERIFY_TIMEOUT:=600}"
: "${TIMESTEP_AUTO_VERIFY:=true}"
: "${TIMESTEP_AUTO_ROLLBACK:=true}"
: "${FORCE_COEFFS_REVIEW:=true}"
: "${FORCE_COEFFS_AUTO_DISCOVER:=false}"
: "${FORCE_COEFFS_CONFIGURE:=false}"
: "${FORCE_COEFFS_RHO_INF:=}"
: "${FORCE_COEFFS_U_INF:=}"
: "${FORCE_COEFFS_AREA_REF:=}"
: "${FORCE_COEFFS_LENGTH_REF:=}"
: "${FORCE_COEFFS_WRITE_INTERVAL:=1}"
: "${FORCE_COEFFS_WINDOW_SAMPLES:=200}"
declare -p FORCE_COEFFS_PATCHES >/dev/null 2>&1 || FORCE_COEFFS_PATCHES=()
declare -p FORCE_COEFFS_CENTER >/dev/null 2>&1 || FORCE_COEFFS_CENTER=()
declare -p FORCE_COEFFS_LIFT_DIR >/dev/null 2>&1 || FORCE_COEFFS_LIFT_DIR=()
declare -p FORCE_COEFFS_DRAG_DIR >/dev/null 2>&1 || FORCE_COEFFS_DRAG_DIR=()
declare -p FORCE_COEFFS_PITCH_AXIS >/dev/null 2>&1 || FORCE_COEFFS_PITCH_AXIS=()

die() {
    printf '%s\n' "$*" >&2
    exit 2
}

validate_boolean() {
    local name=$1
    local value=$2
    [[ "$value" == "true" || "$value" == "false" ]] || \
        die "$name 必须设置为 true 或 false。"
}

validate_relative_path() {
    local label=$1
    local value=$2
    [[ -n "$value" ]] || die "$label 不能为空。"
    [[ "$value" != /* && "$value" != ".." && "$value" != ../* &&
       "$value" != */../* && "$value" != */.. ]] || \
        die "$label 必须是算例内的安全相对路径: $value"
}

validate_config() {
    [[ "$PYTHON_ENV_MODE" == "venv" || "$PYTHON_ENV_MODE" == "system" ]] || \
        die "PYTHON_ENV_MODE 必须设置为 venv 或 system。"
    [[ -n "$PYTHON_COMMAND" && "$PYTHON_COMMAND" != *[[:space:]]* ]] || \
        die "PYTHON_COMMAND 必须是不含参数的命令名或绝对路径。"
    [[ "$CASE_DIR" == /* ]] || die "CASE_DIR 必须是绝对路径。"
    [[ "$PROJECT_DIR" == /* ]] || die "PROJECT_DIR 必须是绝对路径。"
    [[ -d "$PROJECT_DIR" ]] || die "项目目录不存在: $PROJECT_DIR"
    [[ -f "$OPENFOAM_BASHRC" ]] || die "OpenFOAM 环境文件不存在: $OPENFOAM_BASHRC"
    [[ "$MAX_CYCLES" =~ ^[1-9][0-9]*$ ]] || die "MAX_CYCLES 必须是大于 0 的整数。"
    [[ "$RUN_TIMEOUT" =~ ^[0-9]+$ ]] || die "RUN_TIMEOUT 必须是非负整数。"
    [[ "$TAIL_LINES" =~ ^[0-9]+$ ]] || die "TAIL_LINES 必须是非负整数。"
    [[ "$WORKFLOW_LOG_MAX_FILES" =~ ^[1-9][0-9]*$ ]] || die "WORKFLOW_LOG_MAX_FILES 必须是正整数。"
    [[ "$WORKFLOW_LOG_MAX_MB" =~ ^[1-9][0-9]*$ ]] || die "WORKFLOW_LOG_MAX_MB 必须是正整数 MB。"
    [[ "$ANALYZER_EVIDENCE_TARGET_STEPS" =~ ^[1-9][0-9]*$ ]] || die "ANALYZER_EVIDENCE_TARGET_STEPS 必须是正整数。"
    [[ "$ANALYZER_EVIDENCE_BATCH_SCAN_MB" =~ ^[1-9][0-9]*$ ]] || die "ANALYZER_EVIDENCE_BATCH_SCAN_MB 必须是正整数 MB。"
    [[ "$ANALYZER_EVIDENCE_TOTAL_SCAN_MB" =~ ^[1-9][0-9]*$ ]] || die "ANALYZER_EVIDENCE_TOTAL_SCAN_MB 必须是正整数 MB。"
    [[ "$ANALYZER_EVIDENCE_MAX_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "ANALYZER_EVIDENCE_MAX_SECONDS 必须是正整数秒。"
    [[ "$CODEX_RETRY_MAX_ATTEMPTS" =~ ^[1-9][0-9]*$ ]] || die "CODEX_RETRY_MAX_ATTEMPTS 必须是正整数。"
    [[ "$CODEX_RETRY_INITIAL_DELAY" =~ ^[0-9]+$ ]] || die "CODEX_RETRY_INITIAL_DELAY 必须是非负整数秒。"
    [[ "$CODEX_RETRY_MAX_DELAY" =~ ^[0-9]+$ ]] || die "CODEX_RETRY_MAX_DELAY 必须是非负整数秒。"
    [[ "$CODEX_RETRY_MAX_TOTAL_SECONDS" =~ ^[0-9]+$ ]] || die "CODEX_RETRY_MAX_TOTAL_SECONDS 必须是非负整数秒。"
    [[ "$AGENT_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]] || die "AGENT_TIMEOUT_SECONDS 必须是正整数秒。"
    (( CODEX_RETRY_MAX_DELAY >= CODEX_RETRY_INITIAL_DELAY )) || \
        die "CODEX_RETRY_MAX_DELAY 不得小于 CODEX_RETRY_INITIAL_DELAY。"
    validate_boolean MINERU_ENABLED "$MINERU_ENABLED"
    validate_boolean MINERU_FALLBACK_ENABLED "$MINERU_FALLBACK_ENABLED"
    validate_boolean MINERU_ALLOW_URL "$MINERU_ALLOW_URL"
    [[ "$MINERU_MCP_URL" =~ ^https?:// ]] || die "MINERU_MCP_URL 必须是 http(s) URL。"
    validate_relative_path "MINERU_OUTPUT_DIR" "$MINERU_OUTPUT_DIR"
    [[ "$MINERU_OUTPUT_DIR" != task/* && "$MINERU_OUTPUT_DIR" != log/* && "$MINERU_OUTPUT_DIR" != localSolver/* ]] || \
        die "MINERU_OUTPUT_DIR 不得位于 task、log 或旧算例内 localSolver。"
    [[ "$MINERU_RETRY_MAX_ATTEMPTS" =~ ^[1-9][0-9]*$ ]] || die "MINERU_RETRY_MAX_ATTEMPTS 必须是正整数。"
    [[ "$MINERU_RETRY_INITIAL_DELAY" =~ ^[0-9]+$ && "$MINERU_RETRY_MAX_DELAY" =~ ^[0-9]+$ && "$MINERU_RETRY_MAX_TOTAL_SECONDS" =~ ^[0-9]+$ ]] || die "MinerU 重试时间必须是非负整数。"
    (( MINERU_RETRY_MAX_DELAY >= MINERU_RETRY_INITIAL_DELAY )) || die "MINERU_RETRY_MAX_DELAY 不得小于 MINERU_RETRY_INITIAL_DELAY。"
    [[ "$MINERU_MAX_FILE_MB" =~ ^[1-9][0-9]*$ && "$MINERU_MAX_BATCH_FILES" =~ ^[1-9][0-9]*$ ]] || die "MinerU 文件/批次限制必须是正整数。"
    (( ANALYZER_EVIDENCE_BATCH_SCAN_MB >= 4 )) || die "ANALYZER_EVIDENCE_BATCH_SCAN_MB 不得小于 4 MB。"
    (( ANALYZER_EVIDENCE_TOTAL_SCAN_MB >= ANALYZER_EVIDENCE_BATCH_SCAN_MB )) || \
        die "ANALYZER_EVIDENCE_TOTAL_SCAN_MB 不得小于单批容量。"
    [[ -n "$ANALYZER_LOG_REQUEST" ]] || die "ANALYZER_LOG_REQUEST 不能为空。"
    validate_boolean AUTO_INITIALIZE "$AUTO_INITIALIZE"
    validate_boolean ALLOW_SOLVER_COMPILE "$ALLOW_SOLVER_COMPILE"
    validate_boolean READER_ENABLED "$READER_ENABLED"
    validate_boolean USE_PARALLEL_PROFILE "$USE_PARALLEL_PROFILE"
    [[ "$PARALLEL_PROFILE_FILE" == "$WORKFLOW_SCRIPTS_DIR"/performance_profile/* ]] || \
        die "PARALLEL_PROFILE_FILE 必须位于 workflow_scripts/performance_profile/。"
    [[ "$(basename -- "$PARALLEL_PROFILE_FILE")" == "parallel_profile.json" ]] || \
        die "PARALLEL_PROFILE_FILE 文件名必须固定为 parallel_profile.json。"
    [[ "$PARALLEL_BENCHMARK_CELLS" =~ ^[1-9][0-9]*$ ]] || \
        die "PARALLEL_BENCHMARK_CELLS 必须是正整数。"
    [[ "$PARALLEL_BENCHMARK_ITERATIONS" =~ ^[1-9][0-9]*$ ]] || \
        die "PARALLEL_BENCHMARK_ITERATIONS 必须是正整数。"
    [[ "$PARALLEL_BENCHMARK_REPETITIONS" =~ ^[1-9][0-9]*$ ]] || \
        die "PARALLEL_BENCHMARK_REPETITIONS 必须是正整数。"
    validate_boolean PARALLEL_BENCHMARK_CORE_WEIGHTS "$PARALLEL_BENCHMARK_CORE_WEIGHTS"
    [[ "$PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS" =~ ^[1-9][0-9]*$ ]] || \
        die "PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS 必须是正整数。"
    [[ "$PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS" =~ ^[1-9][0-9]*$ ]] || \
        die "PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS 必须是正整数。"
    [[ "$PARALLEL_BENCHMARK_MAX_RANKS" =~ ^[0-9]+$ ]] || \
        die "PARALLEL_BENCHMARK_MAX_RANKS 必须是非负整数。"
    validate_boolean ALLOW_ADJUSTMENT_DURING_ACTIVE_RUN \
        "$ALLOW_ADJUSTMENT_DURING_ACTIVE_RUN"
    validate_boolean TIMESTEP_APPLY "$TIMESTEP_APPLY"
    validate_boolean TIMESTEP_AUTO_VERIFY "$TIMESTEP_AUTO_VERIFY"
    validate_boolean TIMESTEP_AUTO_ROLLBACK "$TIMESTEP_AUTO_ROLLBACK"
    validate_boolean TIMESTEP_FORCE_REFERENCE_OVERRIDE \
        "$TIMESTEP_FORCE_REFERENCE_OVERRIDE"
    case "$RECONSTRUCT_POLICY" in
        latest|all|none) ;;
        *) die "RECONSTRUCT_POLICY 只能是 latest、all 或 none。" ;;
    esac
    validate_boolean FORCE_COEFFS_REVIEW "$FORCE_COEFFS_REVIEW"
    validate_boolean FORCE_COEFFS_AUTO_DISCOVER "$FORCE_COEFFS_AUTO_DISCOVER"
    validate_boolean FORCE_COEFFS_CONFIGURE "$FORCE_COEFFS_CONFIGURE"
    if [[ "$FORCE_COEFFS_AUTO_DISCOVER" == "true" ]]; then
        [[ "$FORCE_COEFFS_REVIEW" == "true" ]] || \
            die "FORCE_COEFFS_AUTO_DISCOVER=true 时必须启用 FORCE_COEFFS_REVIEW。"
    fi
    case "$ADJUSTMENT_TARGET_AGENT" in
        auto|writer|coder|analyzer|reader) ;;
        *) die "ADJUSTMENT_TARGET_AGENT 只能是 auto、writer、coder、analyzer 或 reader；禁止直接指定 runner。" ;;
    esac
    case "$CODER_MODE" in
        auto|always|disabled) ;;
        *) die "CODER_MODE 只能是 auto、always 或 disabled。" ;;
    esac
    [[ "$ADJUSTMENT_TARGET_AGENT" != coder || "$CODER_MODE" != disabled ]] || \
        die "ADJUSTMENT_TARGET_AGENT=coder 与 CODER_MODE=disabled 冲突。"
    if [[ "$ADJUSTMENT_TARGET_AGENT" == "reader" ]]; then
        [[ "$READER_ENABLED" == "true" ]] || \
            die "ADJUSTMENT_TARGET_AGENT=reader 时必须设置 READER_ENABLED=true。"
    fi
    [[ "$TIMESTEP_WINDOW_STEPS" =~ ^[1-9][0-9]*$ ]] || \
        die "TIMESTEP_WINDOW_STEPS 必须是正整数。"
    [[ "$TIMESTEP_VERIFY_STEPS" =~ ^[1-9][0-9]*$ ]] || \
        die "TIMESTEP_VERIFY_STEPS 必须是正整数。"
    [[ "$TIMESTEP_VERIFY_TIMEOUT" =~ ^[0-9]+$ ]] || \
        die "TIMESTEP_VERIFY_TIMEOUT 必须是非负整数。"
    if [[ -n "$TIMESTEP_FIXED_MAX_CO" && -n "$TIMESTEP_FIXED_DELTA_T" ]]; then
        die "TIMESTEP_FIXED_MAX_CO 与 TIMESTEP_FIXED_DELTA_T 只能填写一个。"
    fi
    if [[ "$TIMESTEP_FORCE_REFERENCE_OVERRIDE" == "true" ]]; then
        [[ -n "$TIMESTEP_FIXED_MAX_CO" || -n "$TIMESTEP_FIXED_DELTA_T" ]] || \
            die "强制绕过文献约束时必须填写一个固定 maxCo 或 deltaT。"
    fi
    [[ "$FORCE_COEFFS_WRITE_INTERVAL" =~ ^[1-9][0-9]*$ ]] || \
        die "FORCE_COEFFS_WRITE_INTERVAL 必须是正整数。"
    [[ "$FORCE_COEFFS_WINDOW_SAMPLES" =~ ^[1-9][0-9]*$ ]] || \
        die "FORCE_COEFFS_WINDOW_SAMPLES 必须是正整数。"
    if [[ "$FORCE_COEFFS_CONFIGURE" == "true" ]]; then
        [[ "$FORCE_COEFFS_REVIEW" == "true" ]] || \
            die "FORCE_COEFFS_CONFIGURE=true 时必须启用 FORCE_COEFFS_REVIEW。"
        if [[ "$FORCE_COEFFS_AUTO_DISCOVER" != "true" ]]; then
            [[ ${#FORCE_COEFFS_PATCHES[@]} -gt 0 ]] || \
                die "手工配置 forceCoeffs 时必须填写 FORCE_COEFFS_PATCHES。"
        fi
        local vector_name
        for vector_name in FORCE_COEFFS_CENTER FORCE_COEFFS_LIFT_DIR \
            FORCE_COEFFS_DRAG_DIR FORCE_COEFFS_PITCH_AXIS; do
            local -n vector_ref="$vector_name"
            if [[ "$FORCE_COEFFS_AUTO_DISCOVER" != "true" || ${#vector_ref[@]} -gt 0 ]]; then
                [[ ${#vector_ref[@]} -eq 3 ]] || die "$vector_name 必须包含 3 个数值。"
            fi
        done
        local scalar_name
        for scalar_name in FORCE_COEFFS_RHO_INF FORCE_COEFFS_U_INF \
            FORCE_COEFFS_AREA_REF FORCE_COEFFS_LENGTH_REF; do
            if [[ "$FORCE_COEFFS_AUTO_DISCOVER" != "true" ]]; then
                [[ -n "${!scalar_name}" ]] || die "$scalar_name 不能为空。"
            fi
        done
    fi
    if [[ -z "$CASE_COLLECTION_DIR" ]]; then
        CASE_COLLECTION_DIR=$(dirname -- "$CASE_DIR")
    fi
    [[ "$CASE_COLLECTION_DIR" == /* ]] || die "CASE_COLLECTION_DIR 必须是绝对路径。"
    [[ "$(dirname -- "$CASE_DIR")" == "$CASE_COLLECTION_DIR" ]] || \
        die "CASE_DIR 必须是 CASE_COLLECTION_DIR 的直接子目录。"
    validate_relative_path RUN_SCRIPT "$RUN_SCRIPT"
    validate_relative_path MESH_SCRIPT "$MESH_SCRIPT"
    validate_relative_path CLEAN_SCRIPT "$CLEAN_SCRIPT"
    [[ "$RUN_SCRIPT" != "$MESH_SCRIPT" && "$RUN_SCRIPT" != "$CLEAN_SCRIPT" && \
       "$MESH_SCRIPT" != "$CLEAN_SCRIPT" ]] || \
        die "RUN_SCRIPT、MESH_SCRIPT 和 CLEAN_SCRIPT 必须互不相同。"
    local runner_script
    for runner_script in "${RUNNER_SCRIPTS[@]}"; do
        [[ "$runner_script" != *","* ]] || \
            die "RUNNER_SCRIPTS 元素之间必须使用空格: $runner_script"
        [[ -z "$runner_script" ]] || \
            validate_relative_path "运行脚本" "$runner_script"
        [[ "$runner_script" != "$MESH_SCRIPT" && \
           "$runner_script" != "$CLEAN_SCRIPT" ]] || \
            die "MESH_SCRIPT 和 CLEAN_SCRIPT 对 runner 始终只读，不能加入 RUNNER_SCRIPTS。"
    done
    local reader_directory
    for reader_directory in "${READER_DIRECTORIES[@]}"; do
        validate_relative_path "reader 资料目录" "$reader_directory"
        [[ "$reader_directory" != task && "$reader_directory" != task/* && \
           "$reader_directory" != log && "$reader_directory" != log/* && \
           "$reader_directory" != .git && "$reader_directory" != .git/* && \
           "$reader_directory" != localSolver && \
           "$reader_directory" != localSolver/* ]] || \
            die "reader 资料目录不能与 task、log、.git 或旧算例内 localSolver 重叠。"
    done
    if [[ "$READER_ENABLED" == "true" && ${#READER_DIRECTORIES[@]} -eq 0 ]]; then
        die "READER_ENABLED=true 时必须至少填写一个 READER_DIRECTORIES。"
    fi
}

require_active_environment() {
    if [[ "$PYTHON_ENV_MODE" == "venv" ]]; then
        [[ -n "${VIRTUAL_ENV:-}" ]] || \
            die "当前配置为 venv，但未激活 Python 虚拟环境。"
        if [[ -n "$EXPECTED_VIRTUAL_ENV" && \
              "$VIRTUAL_ENV" != "$EXPECTED_VIRTUAL_ENV" ]]; then
            die "当前虚拟环境为 $VIRTUAL_ENV，预期为 $EXPECTED_VIRTUAL_ENV。"
        fi
    elif [[ -n "${VIRTUAL_ENV:-}" ]]; then
        die "当前配置为 system，但检测到已激活虚拟环境 $VIRTUAL_ENV；请先 deactivate。"
    fi
    command -v "$PYTHON_COMMAND" >/dev/null || \
        die "环境中找不到 Python 解释器: $PYTHON_COMMAND"
    "$PYTHON_COMMAND" -c \
        'import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 14) else 1)' || \
        die "Python 版本必须为 3.10-3.13: $($PYTHON_COMMAND --version 2>&1)"
    local command_name
    for command_name in codex openfoam-team; do
        command -v "$command_name" >/dev/null || die "环境中找不到命令: $command_name"
    done
}

load_openfoam_environment() {
    local source_status
    set +eu
    # shellcheck disable=SC1090
    source "$OPENFOAM_BASHRC"
    source_status=$?
    set -eu
    (( source_status == 0 )) || die "OpenFOAM 环境加载失败，返回码: $source_status"
    [[ -n "${WM_PROJECT_DIR:-}" ]] || die "OpenFOAM 环境加载后 WM_PROJECT_DIR 仍为空。"
}

resolve_script_file() {
    local value=$1
    if [[ "$value" == /* ]]; then
        printf '%s\n' "$value"
    else
        printf '%s/%s\n' "$WORKFLOW_SCRIPTS_DIR" "$value"
    fi
}

initialize_workflow() {
    [[ -d "$CASE_DIR" ]] || die "算例目录不存在: $CASE_DIR"
    local init_args=(
        init
        --case "$CASE_DIR"
        --run-script "$RUN_SCRIPT"
        --mesh-script "$MESH_SCRIPT"
        --clean-script "$CLEAN_SCRIPT"
        --case-collection-dir "$CASE_COLLECTION_DIR"
        --openfoam-bashrc "$OPENFOAM_BASHRC"
        --workflow-log-max-files "$WORKFLOW_LOG_MAX_FILES"
        --workflow-log-max-mb "$WORKFLOW_LOG_MAX_MB"
        --solver-evidence-target-steps "$ANALYZER_EVIDENCE_TARGET_STEPS"
        --solver-evidence-batch-scan-mb "$ANALYZER_EVIDENCE_BATCH_SCAN_MB"
        --solver-evidence-total-scan-mb "$ANALYZER_EVIDENCE_TOTAL_SCAN_MB"
        --solver-evidence-max-seconds "$ANALYZER_EVIDENCE_MAX_SECONDS"
        --codex-retry-max-attempts "$CODEX_RETRY_MAX_ATTEMPTS"
        --codex-retry-initial-delay "$CODEX_RETRY_INITIAL_DELAY"
        --codex-retry-max-delay "$CODEX_RETRY_MAX_DELAY"
        --codex-retry-max-total-seconds "$CODEX_RETRY_MAX_TOTAL_SECONDS"
        --agent-timeout-seconds "$AGENT_TIMEOUT_SECONDS"
        --mineru-enabled "$MINERU_ENABLED"
        --mineru-mcp-url "$MINERU_MCP_URL"
        --mineru-output-dir "$MINERU_OUTPUT_DIR"
        --mineru-retry-max-attempts "$MINERU_RETRY_MAX_ATTEMPTS"
        --mineru-retry-initial-delay "$MINERU_RETRY_INITIAL_DELAY"
        --mineru-retry-max-delay "$MINERU_RETRY_MAX_DELAY"
        --mineru-retry-max-total-seconds "$MINERU_RETRY_MAX_TOTAL_SECONDS"
        --mineru-fallback-enabled "$MINERU_FALLBACK_ENABLED"
        --mineru-allow-url "$MINERU_ALLOW_URL"
        --mineru-max-file-mb "$MINERU_MAX_FILE_MB"
        --mineru-max-batch-files "$MINERU_MAX_BATCH_FILES"
        --reconstruct-policy "$RECONSTRUCT_POLICY"
        --use-parallel-profile "$USE_PARALLEL_PROFILE"
        --parallel-profile-file "$PARALLEL_PROFILE_FILE"
    )
    local runner_script
    for runner_script in "${RUNNER_SCRIPTS[@]}"; do
        [[ -z "$runner_script" ]] || init_args+=(--runner-script "$runner_script")
    done
    openfoam-team "${init_args[@]}"
}

ensure_initialized() {
    [[ -d "$CASE_DIR" ]] || die "算例目录不存在: $CASE_DIR"
    if [[ ! -f "$CASE_DIR/task/workflow.json" ]]; then
        [[ "$AUTO_INITIALIZE" == "true" ]] || \
            die "算例未初始化且 AUTO_INITIALIZE=false。请执行 ./initialize.sh。"
        printf '检测到未初始化算例，正在初始化: %s\n' "$CASE_DIR"
        initialize_workflow
    fi
    require_workflow_contract
}

require_initialized() {
    [[ -d "$CASE_DIR" ]] || die "算例目录不存在: $CASE_DIR"
    [[ -f "$CASE_DIR/task/workflow.json" ]] || \
        die "算例未初始化: $CASE_DIR；请执行 ./initialize.sh。"
    require_workflow_contract
}

require_workflow_contract() {
    local configured_scripts
    configured_scripts=$(
        openfoam-team status --case "$CASE_DIR" | \
            "$PYTHON_COMMAND" -c \
            'import json,sys; c=json.load(sys.stdin); print("\t".join((c["primary_run_script"], c["mesh_validation_script"], c["clean_script"], c["reconstruct_policy"], str(c.get("use_parallel_profile", False)).lower(), c.get("parallel_profile_file", ""))))'
    )
    [[ "$configured_scripts" == "$RUN_SCRIPT"$'\t'"$MESH_SCRIPT"$'\t'"$CLEAN_SCRIPT"$'\t'"$RECONSTRUCT_POLICY"$'\t'"$USE_PARALLEL_PROFILE"$'\t'"$PARALLEL_PROFILE_FILE" ]] || \
        die "脚本、重构或性能报告契约与 workflow.json 不一致；请执行 ./initialize.sh 同步。"
}

submit_request_file() {
    local request_file=$1
    local submission_kind=${2:-initial}
    request_file=$(resolve_script_file "$request_file")
    [[ -s "$request_file" ]] || die "需求文件不存在或为空: $request_file"
    if grep -q 'EDIT_REQUIRED' "$request_file"; then
        die "需求文件仍包含 EDIT_REQUIRED 标记；填写完成并删除该标记后再提交: $request_file"
    fi
    local submit_args=(
        submit
        --case "$CASE_DIR"
        --request-file "$request_file"
        --max-cycles "$MAX_CYCLES"
        --run-timeout "$RUN_TIMEOUT"
        --detach
    )
    if [[ "$submission_kind" == "adjustment" ]]; then
        submit_args+=(--adjustment --entry-agent "$ADJUSTMENT_TARGET_AGENT")
    elif [[ "$submission_kind" != "initial" ]]; then
        die "未知提交类型: $submission_kind"
    fi
    [[ -z "$MODEL" ]] || submit_args+=(--model "$MODEL")
    submit_args+=(--coder-mode "$CODER_MODE")
    [[ -z "$SOLVER_ARTIFACT_ID" ]] || \
        submit_args+=(--solver-artifact-id "$SOLVER_ARTIFACT_ID")
    [[ "$ALLOW_SOLVER_COMPILE" != "true" ]] || \
        submit_args+=(--allow-solver-compile)
    [[ "$ALLOW_ADJUSTMENT_DURING_ACTIVE_RUN" != "true" ]] || \
        submit_args+=(--allow-active-run)
    if [[ "$READER_ENABLED" == "true" ]]; then
        local reader_directory
        for reader_directory in "${READER_DIRECTORIES[@]}"; do
            submit_args+=(--reader-dir "$reader_directory")
        done
    fi
    openfoam-team "${submit_args[@]}"
}

runs_json() {
    openfoam-team runs --case "$CASE_DIR"
}

latest_active_run_id() {
    local value
    value=$(runs_json)
    "$PYTHON_COMMAND" -c 'import json,sys
runs=json.load(sys.stdin)
active={"queued","running","stop_requested"}
print(next((r["run_id"] for r in runs if r.get("status") in active), ""))' <<<"$value"
}

latest_log_path() {
    local value
    value=$(runs_json)
    "$PYTHON_COMMAND" -c 'import json,sys
runs=json.load(sys.stdin)
print(runs[0].get("log_path", "") if runs else "")' <<<"$value"
}

latest_submission_log_path() {
    local value
    value=$(openfoam-team submissions --case "$CASE_DIR")
    "$PYTHON_COMMAND" -c 'import json,sys
items=json.load(sys.stdin)
print(items[0].get("log_path", "") if items else "")' <<<"$value"
}

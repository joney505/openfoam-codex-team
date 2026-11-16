#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

PYTHON_COMMAND="${PYTHON_COMMAND:-python3}"
command -v "$PYTHON_COMMAND" >/dev/null || {
    printf '找不到 Python 解释器: %s\n' "$PYTHON_COMMAND" >&2
    exit 2
}
"$PYTHON_COMMAND" -c \
    'import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 14) else 1)' || {
    printf 'Python 版本必须为 3.10-3.13。\n' >&2
    exit 2
}
cd "$PROJECT_DIR"
mkdir -p "$PROJECT_DIR/temp" "$PROJECT_DIR/log/validation"
export TMPDIR="$PROJECT_DIR/temp"
export PYTHONPYCACHEPREFIX="$PROJECT_DIR/temp/python-cache"
if [[ "${OPENFOAM_TEST_LOG_ACTIVE:-0}" != 1 ]]; then
    OPENFOAM_TEST_LOG_ACTIVE=1 bash "$SCRIPT_DIR/test_project.sh" "$@" 2>&1 | tee "$PROJECT_DIR/log/validation/test-project.log"
    exit "${PIPESTATUS[0]}"
fi

bash -n submit_task.sh
for script in workflow_scripts/*.sh; do
    bash -n "$script"
done
"$PYTHON_COMMAND" -W error::ResourceWarning -m unittest discover -s tests -v
"$PYTHON_COMMAND" -m compileall -q src tests
"$PYTHON_COMMAND" -m json.tool schemas/agent_result.schema.json >/dev/null
"$PYTHON_COMMAND" -m json.tool schemas/timestep_result.schema.json >/dev/null
"$PYTHON_COMMAND" -m json.tool schemas/force_coeffs_discovery.schema.json >/dev/null

MODE_TEST_DIR=$(mktemp -d)
trap 'rm -rf "$MODE_TEST_DIR"' EXIT
TRUE_COMMAND="$(type -P true)"
[[ -n "$TRUE_COMMAND" ]] || {
    echo "找不到外部 true 可执行文件，无法创建环境模式测试替身。" >&2
    exit 1
}
ln -s "$TRUE_COMMAND" "$MODE_TEST_DIR/codex"
ln -s "$TRUE_COMMAND" "$MODE_TEST_DIR/openfoam-team"
mode_test_common="$PROJECT_DIR/workflow_scripts/_common.sh"
mode_test_config="$PROJECT_DIR/workflow_scripts/workflow.conf"
mode_test_path="$MODE_TEST_DIR:$PATH"

env -u VIRTUAL_ENV PATH="$mode_test_path" WORKFLOW_CONFIG="$mode_test_config" \
    bash -c 'source "$1"; PYTHON_ENV_MODE=system; PYTHON_COMMAND="$2"; require_active_environment' \
    _ "$mode_test_common" "$(command -v "$PYTHON_COMMAND")"
VIRTUAL_ENV=/tmp/openfoam-team-test-venv PATH="$mode_test_path" \
    WORKFLOW_CONFIG="$mode_test_config" bash -c \
    'source "$1"; PYTHON_ENV_MODE=venv; EXPECTED_VIRTUAL_ENV="$VIRTUAL_ENV"; PYTHON_COMMAND="$2"; require_active_environment' \
    _ "$mode_test_common" "$(command -v "$PYTHON_COMMAND")"
if VIRTUAL_ENV=/tmp/openfoam-team-test-venv PATH="$mode_test_path" \
    WORKFLOW_CONFIG="$mode_test_config" bash -c \
    'source "$1"; PYTHON_ENV_MODE=system; PYTHON_COMMAND="$2"; require_active_environment' \
    _ "$mode_test_common" "$(command -v "$PYTHON_COMMAND")" 2>/dev/null; then
    printf 'system 模式未拒绝已激活虚拟环境。\n' >&2
    exit 2
fi
printf '项目脚本、单元测试、Python 编译和 JSON Schema 检查全部通过。\n'

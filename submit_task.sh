#!/usr/bin/env bash
set -Eeuo pipefail

INITIALIZE_ONLY=false
if [[ "${1:-}" == "--initialize-only" ]]; then
    INITIALIZE_ONLY=true
    shift
fi
if (( $# != 0 )); then
    printf '用法: %s [--initialize-only]\n' "$0" >&2
    exit 2
fi

# ======================== 修改以下参数 ========================

# Python 环境模式：venv 需要激活脚本；system 直接使用本机 Python。
PYTHON_ENV_MODE="venv"
# 解释器命令或绝对路径，必须为 Python 3.10-3.13。
PYTHON_COMMAND="python3"
# venv 模式必填；system 模式必须留空。
VENV_ACTIVATE="/absolute/path/to/python310-venv/bin/activate"

# 当前算例所使用的 OpenFOAM 环境配置文件。
# 不要混用 OpenFOAM Foundation 版本和 OpenCFD/ESI 版本环境。
OPENFOAM_BASHRC="/absolute/path/to/OpenFOAM/etc/bashrc"

# OpenFOAM 算例绝对路径。
# AUTO_INITIALIZE=true 时无需预先执行 `openfoam-team init`。
# 所有任务文件、日志文件、求解器源码以及计算结果均保存在此目录。
CASE_DIR="/absolute/path/to/CASE"

# 是否在缺少 task/workflow.json 时自动初始化当前算例。
# 推荐保持 true；设为 false 时，未初始化算例会停止并提示手动初始化。
AUTO_INITIALIZE=true

# 自定义求解器或运行时库的算例内工作区。必须是 CASE_DIR 内的安全相对路径。
# 通常保持 localSolver；初始化后修改此参数不会改写已有 workflow.json。
CASE_COLLECTION_DIR=""

# writer 必须创建的唯一生产运行入口；runner 只能前台启动该脚本。
RUN_SCRIPT="run_case.sh"
# writer 必须按当前算例网格方案编写的网格生成与检查脚本。
MESH_SCRIPT="validate_mesh.sh"
# writer 必须编写的运行结果清理脚本，保留经验证基础算例与网格。
CLEAN_SCRIPT="clean_case.sh"
# runner 另外允许修改的辅助脚本。RUN_SCRIPT 已自动授权，不要重复填写。
RUNNER_SCRIPTS=()

# 本任务是否明确启用 reader。任务后建议恢复 false。
READER_ENABLED=false
# reader 获准读取的算例内论文、数据集或辅助材料目录。
# 元素必须是 CASE_DIR 内的相对目录。
READER_DIRECTORIES=()

# 本次任务允许的最大：
# 分析器 -> 编码器 -> 运行器 自动恢复循环次数，同时限制 reader 调用次数。
# 调试阶段建议设置为 2-3。
# 只有在确实需要自动重试时才增加该数值。
MAX_CYCLES=3

# Reader 文档优先使用 WSL 本地 MinerU MCP；失败后有限重试并回退。
MINERU_ENABLED=true
# preprocess 先解析原始材料；preparsed 直接读取已完整解析目录，不再解析。
READER_DOCUMENT_MODE="preprocess"
MINERU_MCP_URL="http://127.0.0.1:8001/mcp"
MINERU_OUTPUT_DIR="papers/mineru_output"
MINERU_RETRY_MAX_ATTEMPTS=3
MINERU_RETRY_INITIAL_DELAY=5
MINERU_RETRY_MAX_DELAY=30
MINERU_RETRY_MAX_TOTAL_SECONDS=90
MINERU_FALLBACK_ENABLED=true
MINERU_ALLOW_URL=false
MINERU_MAX_FILE_MB=512
MINERU_MAX_BATCH_FILES=20

# Codex CLI 模型列表刷新/解析瞬时故障的安全重试。
# 仅在失败 trace 完全没有命令执行时生效，不占用 MAX_CYCLES。
CODEX_RETRY_MAX_ATTEMPTS=3
CODEX_RETRY_INITIAL_DELAY=15
CODEX_RETRY_MAX_DELAY=60
CODEX_RETRY_MAX_TOTAL_SECONDS=180
AGENT_TIMEOUT_SECONDS=1800

# 每次计算任务watcher运行的最大等待时间（秒）。
# 示例：
# 7200  = 2小时
# 86400 = 24小时
# 0     = 不启用自动超时限制
RUN_TIMEOUT=86400

# 可选 Codex 模型指定。
# 留空表示使用当前 Codex CLI 默认模型。
# 只有登录账户中实际可用的模型 ID 才能填写。
MODEL=""

# 是否允许自动修改/编译自定义求解器或运行时库。
#
# false：
#   编码器禁止执行 wmake/wclean/make/编译命令。
#
# true：
#   coder 允许编译，但只能：
#   1. 求解器在 CASE_COLLECTION_DIR/localSolver/solvers/<project>，其他模型在
#      CASE_COLLECTION_DIR/localSolver/src/<project> 内操作；
#   2. Make/files 必须且只能声明一个绝对 EXE 或 LIB 目标；
#   3. 最终产物必须输出到 localSolver/artifacts/<artifact_id>/；
#   4. 永远禁止上传求解器源码或产物到 git 或远程仓库。
ALLOW_SOLVER_COMPILE=false
CODER_MODE="auto"
SOLVER_ARTIFACT_ID=""


# ======================== 输入 CFD 任务要求 ========================
#
# 请在 TASK_REQUEST 标记之间填写完整计算需求。
#
# 建议包含：
# - OpenFOAM 发行版本和具体版本
# - 物理模型
# - 几何尺寸和单位
# - 材料物性
# - 边界条件
# - 网格要求
# - 求解器需求
# - 自定义求解器需求
# - 收敛标准
# - 守恒检查要求
# - 并行计算资源
# - 重启策略
# - 后处理输出要求
# - 禁止执行的操作
#
TASK_REQUEST=$(cat <<'TASK_REQUEST'
OpenFOAM 发行版本和具体版本：

几何模型和单位：

流体物性和物理模型：

初始条件和边界条件：

网格生成方法、目标尺寸以及网格质量限制：

所需求解器能力：

自定义求解器需求、源码基础以及开发原因（如果需要）：

收敛标准、守恒检查以及验证要求：

并行计算资源以及完整计算授权：

计算失败或中断后的重启策略：

需要输出的结果以及后处理要求：

参考材料分析目标（仅当 READER_ENABLED=true 时填写）：

禁止执行的操作：
TASK_REQUEST
)


# ====================== 以下内容通常无需修改 ======================

if [[ "$PYTHON_ENV_MODE" != "venv" && "$PYTHON_ENV_MODE" != "system" ]]; then
    printf 'PYTHON_ENV_MODE 必须设置为 venv 或 system。\n' >&2
    exit 2
fi
if [[ -z "$PYTHON_COMMAND" || "$PYTHON_COMMAND" == *[[:space:]]* ]]; then
    printf 'PYTHON_COMMAND 必须是不含参数的命令名或绝对路径。\n' >&2
    exit 2
fi
if [[ "$PYTHON_ENV_MODE" == "venv" ]]; then
    [[ -f "$VENV_ACTIVATE" ]] || {
        printf '虚拟环境激活文件不存在: %s\n' "$VENV_ACTIVATE" >&2
        exit 2
    }
elif [[ -n "$VENV_ACTIVATE" ]]; then
    printf 'system 模式下 VENV_ACTIVATE 必须留空。\n' >&2
    exit 2
fi
if [[ ! -f "$OPENFOAM_BASHRC" ]]; then
    printf 'OpenFOAM 环境文件不存在: %s\n' "$OPENFOAM_BASHRC" >&2
    exit 2
fi

if [[ ! -d "$CASE_DIR" ]]; then
    printf '算例目录不存在: %s\n' "$CASE_DIR" >&2
    exit 2
fi

if [[ "$ALLOW_SOLVER_COMPILE" != "true" && "$ALLOW_SOLVER_COMPILE" != "false" ]]; then
    printf 'ALLOW_SOLVER_COMPILE 参数必须设置为 true 或 false。\n' >&2
    exit 2
fi

if [[ "$READER_ENABLED" != "true" && "$READER_ENABLED" != "false" ]]; then
    printf 'READER_ENABLED 参数必须设置为 true 或 false。\n' >&2
    exit 2
fi
if [[ "$READER_ENABLED" == "true" && ${#READER_DIRECTORIES[@]} -eq 0 ]]; then
    printf 'READER_ENABLED=true 时必须至少填写一个 READER_DIRECTORIES。\n' >&2
    exit 2
fi

if [[ "$AUTO_INITIALIZE" != "true" && "$AUTO_INITIALIZE" != "false" ]]; then
    printf 'AUTO_INITIALIZE 参数必须设置为 true 或 false。\n' >&2
    exit 2
fi

if [[ ! "$MAX_CYCLES" =~ ^[0-9]+$ || ! "$RUN_TIMEOUT" =~ ^[0-9]+$ ]]; then
    printf 'MAX_CYCLES 和 RUN_TIMEOUT 必须是非负整数。\n' >&2
    exit 2
fi

if (( MAX_CYCLES < 1 )); then
    printf 'MAX_CYCLES 必须 >= 1，RUN_TIMEOUT 必须 >= 0。\n' >&2
    exit 2
fi
if [[ ! "$AGENT_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
    printf 'AGENT_TIMEOUT_SECONDS 必须是正整数秒。\n' >&2
    exit 2
fi

if [[ ! "$CODEX_RETRY_MAX_ATTEMPTS" =~ ^[1-9][0-9]*$ ||
      ! "$CODEX_RETRY_INITIAL_DELAY" =~ ^[0-9]+$ ||
      ! "$CODEX_RETRY_MAX_DELAY" =~ ^[0-9]+$ ||
      ! "$CODEX_RETRY_MAX_TOTAL_SECONDS" =~ ^[0-9]+$ ]]; then
    printf 'Codex 重试参数必须是整数，最大尝试次数必须 >= 1。\n' >&2
    exit 2
fi
if (( CODEX_RETRY_MAX_DELAY < CODEX_RETRY_INITIAL_DELAY )); then
    printf 'CODEX_RETRY_MAX_DELAY 不得小于 CODEX_RETRY_INITIAL_DELAY。\n' >&2
    exit 2
fi
if [[ "$READER_DOCUMENT_MODE" != "preprocess" && "$READER_DOCUMENT_MODE" != "preparsed" ]]; then
    printf 'READER_DOCUMENT_MODE 只能是 preprocess 或 preparsed。\n' >&2
    exit 2
fi
if [[ "$MINERU_ENABLED" != "true" && "$MINERU_ENABLED" != "false" ||
      "$MINERU_FALLBACK_ENABLED" != "true" && "$MINERU_FALLBACK_ENABLED" != "false" ||
      "$MINERU_ALLOW_URL" != "true" && "$MINERU_ALLOW_URL" != "false" ]]; then
    printf 'MinerU 布尔配置必须是 true 或 false。\n' >&2
    exit 2
fi
if [[ ! "$MINERU_MCP_URL" =~ ^https?:// || ! "$MINERU_OUTPUT_DIR" =~ ^[^/].* ||
      "$MINERU_OUTPUT_DIR" == task/* || "$MINERU_OUTPUT_DIR" == log/* ||
      "$MINERU_OUTPUT_DIR" == localSolver/* ]]; then
    printf 'MinerU URL 或输出目录配置无效。\n' >&2
    exit 2
fi

[[ -n "$CASE_COLLECTION_DIR" ]] || CASE_COLLECTION_DIR=$(dirname -- "$CASE_DIR")
if [[ "$CASE_COLLECTION_DIR" != /* || "$(dirname -- "$CASE_DIR")" != "$CASE_COLLECTION_DIR" ]]; then
    printf 'CASE_DIR 必须是绝对 CASE_COLLECTION_DIR 的直接子目录。\n' >&2
    exit 2
fi
case "$CODER_MODE" in
    auto|always|disabled) ;;
    *) printf 'CODER_MODE 只能是 auto、always 或 disabled。\n' >&2; exit 2 ;;
esac

if [[ -z "$RUN_SCRIPT" || "$RUN_SCRIPT" == /* ||
      "$RUN_SCRIPT" == ".." || "$RUN_SCRIPT" == ../* ||
      "$RUN_SCRIPT" == */../* || "$RUN_SCRIPT" == */.. ]]; then
    printf 'RUN_SCRIPT 必须是 CASE_DIR 内的安全非空相对路径。\n' >&2
    exit 2
fi

for script_contract in "$MESH_SCRIPT" "$CLEAN_SCRIPT"; do
    if [[ -z "$script_contract" || "$script_contract" == /* ||
          "$script_contract" == ".." || "$script_contract" == ../* ||
          "$script_contract" == */../* || "$script_contract" == */.. ]]; then
        printf 'MESH_SCRIPT 和 CLEAN_SCRIPT 必须是 CASE_DIR 内的安全非空相对路径。\n' >&2
        exit 2
    fi
done
if [[ "$RUN_SCRIPT" == "$MESH_SCRIPT" || "$RUN_SCRIPT" == "$CLEAN_SCRIPT" ||
      "$MESH_SCRIPT" == "$CLEAN_SCRIPT" ]]; then
    printf 'RUN_SCRIPT、MESH_SCRIPT 和 CLEAN_SCRIPT 必须互不相同。\n' >&2
    exit 2
fi

for runner_script in "${RUNNER_SCRIPTS[@]}"; do
    if [[ "$runner_script" == *","* ]]; then
        printf 'RUNNER_SCRIPTS 元素之间必须使用空格，不能使用逗号: %s\n' \
            "$runner_script" >&2
        exit 2
    fi
    if [[ "$runner_script" == /* || "$runner_script" == ".." ||
          "$runner_script" == ../* || "$runner_script" == */../* ||
          "$runner_script" == */.. ]]; then
        printf '运行脚本必须是 CASE_DIR 内的安全相对路径: %s\n' \
            "$runner_script" >&2
        exit 2
    fi
    if [[ "$runner_script" == "$MESH_SCRIPT" ||
          "$runner_script" == "$CLEAN_SCRIPT" ]]; then
        printf 'MESH_SCRIPT 和 CLEAN_SCRIPT 对 runner 始终只读，不能加入 RUNNER_SCRIPTS。\n' >&2
        exit 2
    fi
done

for reader_directory in "${READER_DIRECTORIES[@]}"; do
    if [[ -z "$reader_directory" || "$reader_directory" == /* ||
          "$reader_directory" == ".." || "$reader_directory" == ../* ||
          "$reader_directory" == */../* || "$reader_directory" == */.. ]]; then
        printf 'reader 资料目录必须是 CASE_DIR 内的安全非空相对路径: %s\n' \
            "$reader_directory" >&2
        exit 2
    fi
    if [[ "$reader_directory" == task || "$reader_directory" == task/* ||
          "$reader_directory" == log || "$reader_directory" == log/* ||
          "$reader_directory" == .git || "$reader_directory" == .git/* ||
          "$reader_directory" == localSolver ||
          "$reader_directory" == localSolver/* ]]; then
        printf 'reader 资料目录不能与 task、log、.git 或旧算例内 localSolver 重叠。\n' >&2
        exit 2
    fi
done


# Python/OpenFOAM 环境脚本可能读取尚未定义的可选变量（例如 ZSH_NAME），
# 也可能包含返回非零但不代表加载失败的探测命令。
# 仅在加载环境时临时关闭 errexit/nounset，随后检查返回码并恢复严格模式。
set +eu

# 按选定模式加载 Python 环境。
python_source_status=0
if [[ "$PYTHON_ENV_MODE" == "venv" ]]; then
    # shellcheck disable=SC1090
    source "$VENV_ACTIVATE"
    python_source_status=$?
elif [[ -n "${VIRTUAL_ENV:-}" ]]; then
    printf 'system 模式检测到已激活虚拟环境 %s；请先 deactivate。\n' \
        "$VIRTUAL_ENV" >&2
    exit 2
fi

# 加载 OpenFOAM 环境
# shellcheck disable=SC1090
source "$OPENFOAM_BASHRC"
openfoam_source_status=$?

set -eu

if (( python_source_status != 0 || openfoam_source_status != 0 )); then
    printf '环境加载失败: Python=%s, OpenFOAM=%s\n' \
        "$python_source_status" "$openfoam_source_status" >&2
    exit 2
fi

if [[ -z "${WM_PROJECT_DIR:-}" ]]; then
    printf 'OpenFOAM 环境加载后 WM_PROJECT_DIR 仍为空。\n' >&2
    exit 2
fi


# 检查 Python 版本和必要命令。
if ! command -v "$PYTHON_COMMAND" >/dev/null; then
    printf '环境中找不到 Python 解释器: %s\n' "$PYTHON_COMMAND" >&2
    exit 2
fi
if ! "$PYTHON_COMMAND" -c \
    'import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 14) else 1)'; then
    printf 'Python 版本必须为 3.10-3.13: %s\n' \
        "$("$PYTHON_COMMAND" --version 2>&1)" >&2
    exit 2
fi
for required_command in codex openfoam-team; do
    if ! command -v "$required_command" >/dev/null; then
        printf '环境中找不到必要命令: %s\n' "$required_command" >&2
        exit 2
    fi
done


# 缺少配置时自动初始化；--initialize-only 会显式同步配置。SQLite 和历史记录不会被覆盖。
workflow_config="$CASE_DIR/task/workflow.json"
if [[ ! -f "$workflow_config" || "$INITIALIZE_ONLY" == "true" ]]; then
    if [[ ! -f "$workflow_config" && "$AUTO_INITIALIZE" != "true" ]]; then
        printf '算例尚未初始化，且 AUTO_INITIALIZE=false: %s\n' "$workflow_config" >&2
        exit 2
    fi

    init_args=(
        init
        --case "$CASE_DIR"
        --run-script "$RUN_SCRIPT"
        --mesh-script "$MESH_SCRIPT"
        --clean-script "$CLEAN_SCRIPT"
        --case-collection-dir "$CASE_COLLECTION_DIR"
        --openfoam-bashrc "$OPENFOAM_BASHRC"
        --mineru-enabled "$MINERU_ENABLED"
        --reader-document-mode "$READER_DOCUMENT_MODE"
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
        --codex-retry-max-attempts "$CODEX_RETRY_MAX_ATTEMPTS"
        --codex-retry-initial-delay "$CODEX_RETRY_INITIAL_DELAY"
        --codex-retry-max-delay "$CODEX_RETRY_MAX_DELAY"
        --codex-retry-max-total-seconds "$CODEX_RETRY_MAX_TOTAL_SECONDS"
        --agent-timeout-seconds "$AGENT_TIMEOUT_SECONDS"
    )
    for runner_script in "${RUNNER_SCRIPTS[@]}"; do
        if [[ -n "$runner_script" ]]; then
            init_args+=(--runner-script "$runner_script")
        fi
    done
    printf '首次运行，正在初始化工作流: %s\n' "$CASE_DIR"
    openfoam-team "${init_args[@]}"
fi

# 检查 OpenFOAM Team 工作流状态和唯一主运行脚本契约。
workflow_status=$(openfoam-team status --case "$CASE_DIR")
configured_scripts=$(
    "$PYTHON_COMMAND" -c \
        'import json,sys; c=json.load(sys.stdin); print("\t".join((c["primary_run_script"], c["mesh_validation_script"], c["clean_script"])))' \
        <<<"$workflow_status"
)
expected_scripts="$RUN_SCRIPT"$'\t'"$MESH_SCRIPT"$'\t'"$CLEAN_SCRIPT"
if [[ "$configured_scripts" != "$expected_scripts" ]]; then
    printf '三个脚本契约与 workflow.json 不一致；请先使用 --initialize-only 同步。\n' >&2
    exit 2
fi

if [[ "$INITIALIZE_ONLY" == "true" ]]; then
    printf '工作流初始化和配置检查完成: %s\n' "$CASE_DIR"
    exit 0
fi


submit_args=(
    submit
    --case "$CASE_DIR"
    --request "$TASK_REQUEST"
    --max-cycles "$MAX_CYCLES"
    --run-timeout "$RUN_TIMEOUT"
    --detach
    --coder-mode "$CODER_MODE"
)
[[ -z "$SOLVER_ARTIFACT_ID" ]] || submit_args+=(--solver-artifact-id "$SOLVER_ARTIFACT_ID")


if [[ -n "$MODEL" ]]; then
    submit_args+=(--model "$MODEL")
fi


if [[ "$ALLOW_SOLVER_COMPILE" == "true" ]]; then
    submit_args+=(--allow-solver-compile)
fi

if [[ "$READER_ENABLED" == "true" ]]; then
    for reader_directory in "${READER_DIRECTORIES[@]}"; do
        submit_args+=(--reader-dir "$reader_directory")
    done
fi


printf '正在提交 OpenFOAM 工作流任务，算例路径: %s\n' "$CASE_DIR"
printf '自定义求解器编译权限: %s\n' "$ALLOW_SOLVER_COMPILE"


openfoam-team "${submit_args[@]}"

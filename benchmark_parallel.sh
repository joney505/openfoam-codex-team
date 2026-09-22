#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# 独立基准参数。可在命令前用同名环境变量覆盖，不读取任何算例配置。
: "${PYTHON_COMMAND:=python3}"
: "${PARALLEL_BENCHMARK_CELLS:=1000000}"
: "${PARALLEL_BENCHMARK_ITERATIONS:=100}"
: "${PARALLEL_BENCHMARK_REPETITIONS:=3}"
: "${PARALLEL_BENCHMARK_CORE_WEIGHTS:=true}"
: "${PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS:=20}"
: "${PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS:=2}"
: "${PARALLEL_BENCHMARK_MAX_RANKS:=0}"

die() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ -n "$PYTHON_COMMAND" && "$PYTHON_COMMAND" != *[[:space:]]* ]] || \
    die "PYTHON_COMMAND 必须是不含参数的命令名或绝对路径。"
command -v "$PYTHON_COMMAND" >/dev/null 2>&1 || die "找不到 Python 解释器: $PYTHON_COMMAND"
"$PYTHON_COMMAND" -c \
    'import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 14) else 1)' || \
    die "Python 版本必须为 3.10-3.13。"
"$PYTHON_COMMAND" -c 'import openfoam_team' >/dev/null 2>&1 || \
    die "当前 Python 未安装 openfoam-codex-team；请先完成项目安装。"
[[ "$PARALLEL_BENCHMARK_CELLS" =~ ^[1-9][0-9]*$ ]] || die "PARALLEL_BENCHMARK_CELLS 必须是正整数。"
[[ "$PARALLEL_BENCHMARK_ITERATIONS" =~ ^[1-9][0-9]*$ ]] || die "PARALLEL_BENCHMARK_ITERATIONS 必须是正整数。"
[[ "$PARALLEL_BENCHMARK_REPETITIONS" =~ ^[1-9][0-9]*$ ]] || die "PARALLEL_BENCHMARK_REPETITIONS 必须是正整数。"
[[ "$PARALLEL_BENCHMARK_CORE_WEIGHTS" == true || "$PARALLEL_BENCHMARK_CORE_WEIGHTS" == false ]] || \
    die "PARALLEL_BENCHMARK_CORE_WEIGHTS 必须为 true 或 false。"
[[ "$PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS" =~ ^[1-9][0-9]*$ ]] || die "PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS 必须是正整数。"
[[ "$PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS" =~ ^[1-9][0-9]*$ ]] || die "PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS 必须是正整数。"
[[ "$PARALLEL_BENCHMARK_MAX_RANKS" =~ ^[0-9]+$ ]] || die "PARALLEL_BENCHMARK_MAX_RANKS 必须是非负整数。"
[[ -n "${WM_PROJECT_DIR:-}" ]] || \
    die "OpenFOAM 环境未加载；请先 source 对应版本的 etc/bashrc。"

profile_dir="$PROJECT_ROOT/performance_profile"
printf '即将运行可选的 OpenFOAM 单机 MPI 基准。现有有效报告只会在全部测试成功后替换。\n'
printf '目标单元=%s，迭代=%s，重复=%s，最大 ranks=%s\n' \
    "$PARALLEL_BENCHMARK_CELLS" "$PARALLEL_BENCHMARK_ITERATIONS" \
    "$PARALLEL_BENCHMARK_REPETITIONS" "$PARALLEL_BENCHMARK_MAX_RANKS"
printf '核心权重测试=%s，权重迭代=%s，权重重复=%s；候选由可用 CPU 和最大 ranks 自动生成。\n' \
    "$PARALLEL_BENCHMARK_CORE_WEIGHTS" "$PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS" \
    "$PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS"

"$PYTHON_COMMAND" -m openfoam_team.parallel_benchmark \
    --output-dir "$profile_dir" \
    --cells "$PARALLEL_BENCHMARK_CELLS" \
    --iterations "$PARALLEL_BENCHMARK_ITERATIONS" \
    --repetitions "$PARALLEL_BENCHMARK_REPETITIONS" \
    --max-ranks "$PARALLEL_BENCHMARK_MAX_RANKS" \
    --core-weights "$PARALLEL_BENCHMARK_CORE_WEIGHTS" \
    --core-weight-iterations "$PARALLEL_BENCHMARK_CORE_WEIGHT_ITERATIONS" \
    --core-weight-repetitions "$PARALLEL_BENCHMARK_CORE_WEIGHT_REPETITIONS"

printf '机器报告：%s\n' "$profile_dir/parallel_profile.json"
printf '人类报告：%s\n' "$profile_dir/parallel_profile.md"

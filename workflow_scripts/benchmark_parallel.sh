#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "$SCRIPT_DIR/_common.sh"

validate_config
require_active_environment
load_openfoam_environment

profile_dir=$(dirname -- "$PARALLEL_PROFILE_FILE")
printf '即将运行可选的 OpenFOAM 单机 MPI 基准。现有有效报告只会在全部测试成功后替换。\n'
printf '目标单元=%s，迭代=%s，重复=%s，最大 ranks=%s\n' \
    "$PARALLEL_BENCHMARK_CELLS" "$PARALLEL_BENCHMARK_ITERATIONS" \
    "$PARALLEL_BENCHMARK_REPETITIONS" "$PARALLEL_BENCHMARK_MAX_RANKS"
printf '核心权重测试=%s，权重迭代=%s，权重重复=%s；候选包含 6 ranks（机器允许时）。\n' \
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

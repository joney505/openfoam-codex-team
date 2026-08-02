#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

[[ -n "${VIRTUAL_ENV:-}" ]] || {
    printf '当前未激活 Python 虚拟环境。\n' >&2
    exit 2
}
command -v python >/dev/null || {
    printf '当前虚拟环境中找不到 python。\n' >&2
    exit 2
}
cd "$PROJECT_DIR"

bash -n submit_task.sh
for script in workflow_scripts/*.sh; do
    bash -n "$script"
done
python -W error::ResourceWarning -m unittest discover -s tests -v
python -m compileall -q src tests
python -m json.tool schemas/agent_result.schema.json >/dev/null
python -m json.tool schemas/timestep_result.schema.json >/dev/null
printf '项目脚本、单元测试、Python 编译和 JSON Schema 检查全部通过。\n'

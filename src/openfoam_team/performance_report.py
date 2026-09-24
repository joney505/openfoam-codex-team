"""Read the optional external CPU/OpenFOAM benchmark report for agent context."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


REPORT_SCHEMA = "cpu-openfoam-benchmark/agent-report/v1"
REPORT_RELATIVE_PATH = Path("agent_report/report.json")
MAX_REPORT_BYTES = 128 * 1024


def load_performance_report(config: dict[str, Any]) -> dict[str, Any]:
    if not config.get("use_performance_report", False):
        return {"enabled": False, "status": "未启用"}

    directory = str(config.get("performance_report_dir", "")).strip()
    if not directory:
        return {"enabled": True, "status": "未配置性能报告目录"}
    path = Path(directory).expanduser() / REPORT_RELATIVE_PATH
    if not path.is_file() or path.is_symlink():
        return {"enabled": True, "status": "报告不存在或不是普通文件", "path": str(path)}
    try:
        if path.stat().st_size > MAX_REPORT_BYTES:
            raise ValueError("报告超过 128 KiB")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("schema") != REPORT_SCHEMA:
            raise ValueError("报告 schema 不匹配")
        if value.get("status") not in {"complete", "partial"}:
            raise ValueError("报告未完成")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        return {"enabled": True, "status": f"报告不可用：{exc}", "path": str(path)}

    topology = value.get("topology") if isinstance(value.get("topology"), dict) else {}
    mpi = value.get("mpi") if isinstance(value.get("mpi"), dict) else {}
    openfoam = value.get("openfoam") if isinstance(value.get("openfoam"), dict) else {}
    recommendation = value.get("recommendation") if isinstance(value.get("recommendation"), dict) else {}
    return {
        "enabled": True,
        "status": value["status"],
        "path": str(path),
        "generated_at": value.get("generated_at"),
        "topology": {key: topology.get(key) for key in (
            "available_logical_cpus", "linux_core_groups", "host_physical_cores",
            "visible_sockets", "visible_numa_nodes", "smt", "heterogeneous", "reliability",
        )},
        "mpi": {key: mpi.get(key) for key in (
            "implementation", "version", "core_binding_verified",
        )},
        "openfoam": {key: openfoam.get(key) for key in ("status", "scaling")},
        "recommendation": {key: recommendation.get(key) for key in (
            "ranks", "range", "basis", "validated_by_openfoam_scaling", "binding",
            "binding_verified", "mapping", "decomposition", "numa_strategy", "smt_strategy",
        )},
        "limitations": value.get("limitations", [])[:4],
    }

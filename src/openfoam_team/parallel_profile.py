from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict


PROFILE_SCHEMA = "openfoam-parallel-profile/v1"


def load_parallel_profile(config: Dict[str, Any]) -> Dict[str, Any]:
    if not config.get("use_parallel_profile", False):
        return {"enabled": False, "status": "配置为不读取性能报告"}
    path = Path(str(config.get("parallel_profile_file", ""))).expanduser()
    if not path.is_file() or path.is_symlink():
        return {
            "enabled": True,
            "status": "已启用，但性能报告不存在或不是普通文件",
            "path": str(path),
        }
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "enabled": True,
            "status": f"性能报告无法读取：{exc}",
            "path": str(path),
        }
    if value.get("schema") != PROFILE_SCHEMA or value.get("status") != "completed":
        return {
            "enabled": True,
            "status": "性能报告 Schema 或完成状态无效",
            "path": str(path),
        }
    benchmark = value.get("benchmark", {})
    recommendations = value.get("recommendations", {})
    return {
        "enabled": True,
        "status": "可用；长期有效，直到人类重新运行完整基准并替换报告",
        "path": str(path),
        "generated_at": value.get("generated_at", ""),
        "scope": value.get("scope", ""),
        "hardware": {
            key: value.get("hardware", {}).get(key)
            for key in (
                "cpu_model",
                "physical_cores_detected",
                "logical_cpus_available",
                "available_cpu_ids",
                "kernel",
                "platform",
            )
        },
        "openfoam": value.get("openfoam", {}),
        "benchmark": {
            "solver": benchmark.get("solver"),
            "cells": benchmark.get("cells"),
            "iterations": benchmark.get("iterations"),
            "repetitions": benchmark.get("repetitions"),
            "tested_ranks": benchmark.get("tested_ranks", []),
        },
        "recommendations": recommendations,
        "core_performance": {
            "enabled": value.get("hardware", {})
            .get("core_performance", {})
            .get("enabled", False),
            "preferred_cpu_order": value.get("hardware", {})
            .get("core_performance", {})
            .get("preferred_cpu_order", []),
            "weight_min": value.get("hardware", {})
            .get("core_performance", {})
            .get("weight_min"),
            "weight_max": value.get("hardware", {})
            .get("core_performance", {})
            .get("weight_max"),
            "spread_percent": value.get("hardware", {})
            .get("core_performance", {})
            .get("spread_percent"),
            "heterogeneous_hint": value.get("hardware", {})
            .get("core_performance", {})
            .get("heterogeneous_hint"),
            "processor_weight_candidates": value.get("hardware", {})
            .get("core_performance", {})
            .get("processor_weight_candidates", []),
        },
        "limitations": value.get("limitations", []),
    }

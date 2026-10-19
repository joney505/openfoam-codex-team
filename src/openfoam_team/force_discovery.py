from __future__ import annotations

from .resources import schema_path
from .locking import serialized_case

import json
import os
import uuid
from pathlib import Path
from typing import Any, Optional

from .agent_status import write_agent_status
from .codex_backend import CodexCliBackend, CodexInvocationError
from .force_coeffs import (
    detect_force_coeffs_capability,
    ensure_force_coeffs,
    validate_force_coeffs_configuration,
)
from .guard import RunnerGuard
from .prompts import CHINESE_OUTPUT_REQUIREMENT
from .storage import append_event, append_history


CONFIG_KEYS = (
    "patches",
    "rho_inf",
    "u_inf",
    "area_ref",
    "length_ref",
    "center",
    "lift_direction",
    "drag_direction",
    "pitch_axis",
)


@serialized_case
def discover_force_coeffs(
    case_dir: Path,
    *,
    configure: bool = False,
    overrides: Optional[dict[str, Any]] = None,
    write_interval: int = 1,
    model: Optional[str] = None,
    backend: Optional[CodexCliBackend] = None,
) -> dict[str, Any]:
    case_dir = case_dir.resolve()
    discovery_id = str(uuid.uuid4())
    capability = detect_force_coeffs_capability()
    result: dict[str, Any] = {
        "discovery_id": discovery_id,
        "capability": capability,
        "configured": False,
        "configuration": None,
    }
    if not capability["supported"]:
        result["status"] = "unsupported"
        result["summary"] = capability["reason"]
        _record_discovery(case_dir, discovery_id, "orchestrator", result, "human")
        _finish_status(case_dir, discovery_id, result["status"], result["summary"])
        return result

    schema = schema_path("force_coeffs_discovery")
    if backend is None:
        backend = CodexCliBackend(schema_path=schema, model=model)
    overrides = {
        key: value
        for key, value in (overrides or {}).items()
        if value not in (None, [], "")
    }
    write_agent_status(
        case_dir,
        task_id=discovery_id,
        phase="waiting_for_agent",
        current_agent="analyzer",
        previous_agent="human",
        waiting_for="analyzer 提取 forceCoeffs 参数和候选",
        summary="正在只读检查算例几何、边界、物性和参考定义。",
        worker_pid=os.getpid(),
    )
    analyzer = _invoke_analyzer(backend, case_dir, overrides)
    analyzer.pop("_trace_commands", None)
    analyzer = _validate_discovery(
        analyzer,
        overrides,
        write_interval,
        {"ready", "needs_confirmation", "blocked"},
    )
    result["analyzer"] = analyzer
    destination = "writer" if configure and analyzer["status"] == "ready" else "human"
    _record_discovery(case_dir, discovery_id, "analyzer", analyzer, destination)
    if not configure or analyzer["status"] != "ready":
        result["status"] = analyzer["status"]
        result["summary"] = analyzer["summary"]
        _finish_status(case_dir, discovery_id, result["status"], result["summary"])
        return result

    write_agent_status(
        case_dir,
        task_id=discovery_id,
        phase="waiting_for_agent",
        current_agent="writer",
        previous_agent="analyzer",
        waiting_for="writer 复核 forceCoeffs 参数依据",
        summary=analyzer["summary"],
        worker_pid=os.getpid(),
    )
    writer = _invoke_writer(backend, case_dir, analyzer, overrides)
    writer.pop("_trace_commands", None)
    writer = _validate_discovery(
        writer,
        overrides,
        write_interval,
        {"approved", "needs_confirmation", "blocked"},
    )
    if writer["status"] == "approved" and not _same_configuration(analyzer, writer):
        writer["status"] = "blocked"
        writer["summary"] = "writer 改变了 analyzer 的选定参数，编排器拒绝配置。"
        writer["risks"] = list(writer.get("risks") or []) + [
            "审核角色不得静默改写候选值。"
        ]
    _record_discovery(
        case_dir,
        discovery_id,
        "writer",
        writer,
        "orchestrator" if writer["status"] == "approved" else "human",
    )
    result["writer"] = writer
    if writer["status"] != "approved":
        result["status"] = writer["status"]
        result["summary"] = writer["summary"]
        _finish_status(case_dir, discovery_id, result["status"], result["summary"])
        return result

    configuration = ensure_force_coeffs(
        case_dir,
        capability,
        patches=writer["patches"],
        rho_inf=writer["rho_inf"],
        u_inf=writer["u_inf"],
        area_ref=writer["area_ref"],
        length_ref=writer["length_ref"],
        center_of_rotation=writer["center"],
        lift_direction=writer["lift_direction"],
        drag_direction=writer["drag_direction"],
        pitch_axis=writer["pitch_axis"],
        write_interval=write_interval,
    )
    result.update(
        status=configuration["status"],
        summary=configuration.get("reason", "forceCoeffs 参数已审核并交由编排器配置。"),
        configured=bool(configuration.get("changed")),
        configuration=configuration,
    )
    _record_configuration(case_dir, discovery_id, result)
    _finish_status(case_dir, discovery_id, result["status"], result["summary"])
    return result


def _invoke_analyzer(
    backend: CodexCliBackend, case_dir: Path, overrides: dict[str, Any]
) -> dict[str, Any]:
    prompt = f"""
{CHINESE_OUTPUT_REQUIREMENT}

你是 OpenFOAM 工作流中的 analyzer。只读检查当前算例，推导 forceCoeffs 的 patches、rhoInf、
magUInf、Aref、lRef、CofR、liftDir、dragDir 和 pitchAxis。禁止修改文件、禁止执行求解器，禁止读取
task/history.md 和 task/reader_report.md。必须检查 boundary、速度边界、物性、几何点/网格尺度、
坐标系、流动类型和已有规范。每个值给出文件及条目证据和明确计算过程。

不可唯一确定的参考面积、参考长度、速度、方向或受力部件必须写入 ambiguous_parameters，并在
candidates 中列出候选、依据和采用错误候选的风险；此时 status=needs_confirmation。不得把稳定性
经验或文件名猜测冒充证据。强可压缩、变密度、反应流或多相若不适合常量 rhoInf，必须阻止自动
配置。人类覆盖值是已确认约束，必须原样采用，但仍要检查与算例是否明显矛盾。

只有所有参数唯一、证据充分且适合当前工作流固定生成的 rho rhoInf 语法时才返回 status=ready。
输出严格匹配 schema。
人类覆盖值：{json.dumps(overrides, ensure_ascii=False)}
""".strip()
    try:
        return backend.invoke("analyzer", case_dir, prompt)
    except (CodexInvocationError, OSError) as exc:
        return _blocked(str(exc))


def _invoke_writer(
    backend: CodexCliBackend,
    case_dir: Path,
    analyzer: dict[str, Any],
    overrides: dict[str, Any],
) -> dict[str, Any]:
    prompt = f"""
{CHINESE_OUTPUT_REQUIREMENT}

你是 OpenFOAM 工作流中的 writer，本轮只读复核 analyzer 提出的 forceCoeffs 参数。禁止修改文件、
禁止运行网格或求解器。核对 patch 存在性、物性和速度来源、面积/长度计算、坐标方向、单位、
二维展向约定及恒定 rhoInf 适用性。参数和证据均可靠则原样返回并设置 status=approved；存在歧义
则 status=needs_confirmation；存在错误则 status=blocked。不得静默改变任何选定参数。
人类覆盖值：{json.dumps(overrides, ensure_ascii=False)}
analyzer 结果：{json.dumps(analyzer, ensure_ascii=False)}
""".strip()
    guard = RunnerGuard(case_dir, [])
    guard.capture()
    try:
        invoke_read_only = getattr(backend, "invoke_read_only", None)
        if invoke_read_only is None:
            result = backend.invoke("writer", case_dir, prompt)
        else:
            result = invoke_read_only("writer", case_dir, prompt)
    except (CodexInvocationError, OSError) as exc:
        result = _blocked(str(exc))
    finally:
        violations = guard.restore_violations()
    if violations:
        result = _blocked("writer 越权修改文件，编排器已回滚：" + ", ".join(violations))
    return result


def _validate_discovery(
    value: dict[str, Any],
    overrides: dict[str, Any],
    write_interval: int,
    allowed_statuses: set[str],
) -> dict[str, Any]:
    if value.get("status") not in allowed_statuses:
        return _blocked("forceCoeffs Agent 返回了当前角色不允许的状态。")
    if value.get("status") == "needs_confirmation" and (
        not value.get("ambiguous_parameters") or not value.get("candidates")
    ):
        return _blocked("不唯一参数必须同时提供参数名、候选值、依据和风险。")
    if value.get("status") in {"ready", "approved"}:
        if value.get("ambiguous_parameters"):
            value["status"] = "needs_confirmation"
            value["summary"] = "仍有不唯一参数，必须由人类确认后才能配置。"
            return value
        if value.get("confidence") != "high":
            value["status"] = "needs_confirmation"
            value["summary"] = "参数置信度不足，必须由人类确认后才能配置。"
            value["ambiguous_parameters"] = ["overall_confidence"]
            value["candidates"] = list(value.get("candidates") or []) + [
                {
                    "parameter": "overall_confidence",
                    "value": value.get("confidence", "unknown"),
                    "basis": "Agent 未能给出高置信度的唯一参数集。",
                    "risk": "自动配置可能产生不可比较或符号错误的系数。",
                }
            ]
            return value
        if not value.get("evidence") or not value.get("calculations"):
            return _blocked("确定参数必须提供文件证据和计算过程。")
        try:
            for key, expected in overrides.items():
                if value.get(key) != expected:
                    raise ValueError(f"未原样采用人类覆盖值：{key}")
            validate_force_coeffs_configuration(
                patches=value["patches"],
                rho_inf=float(value["rho_inf"]),
                u_inf=float(value["u_inf"]),
                area_ref=float(value["area_ref"]),
                length_ref=float(value["length_ref"]),
                center_of_rotation=value["center"],
                lift_direction=value["lift_direction"],
                drag_direction=value["drag_direction"],
                pitch_axis=value["pitch_axis"],
                write_interval=write_interval,
            )
        except (KeyError, TypeError, ValueError) as exc:
            return _blocked(f"forceCoeffs 自动发现结果未通过确定性校验：{exc}")
    return value


def _same_configuration(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return all(left.get(key) == right.get(key) for key in CONFIG_KEYS)


def _finish_status(
    case_dir: Path, task_id: str, status: str, summary: str
) -> None:
    completed = status in {"ready", "configured_live", "already_configured"}
    write_agent_status(
        case_dir,
        task_id=task_id,
        phase="completed" if completed else "waiting_for_human",
        previous_agent="orchestrator",
        next_agent="" if completed else "human",
        waiting_for="" if completed else "人类检查候选、风险或错误",
        summary=summary,
    )


def _record_discovery(
    case_dir: Path,
    task_id: str,
    role: str,
    value: dict[str, Any],
    destination: str,
) -> None:
    details = list(value.get("evidence") or [])
    selected = {key: value.get(key) for key in CONFIG_KEYS}
    details.append("选定参数：" + json.dumps(selected, ensure_ascii=False))
    details.extend(value.get("calculations") or [])
    details.extend(f"风险：{item}" for item in value.get("risks") or [])
    details.extend(
        f"候选 {item.get('parameter')}={item.get('value')}；依据：{item.get('basis')}；风险：{item.get('risk')}"
        for item in value.get("candidates") or []
    )
    if value.get("ambiguous_parameters"):
        details.append("待人类确认：" + ", ".join(value["ambiguous_parameters"]))
    payload = {
        "status": value.get("status", "blocked"),
        "summary": value.get("summary", "forceCoeffs 自动发现没有摘要。"),
        "details": details,
        "files_changed": [],
        "commands": [],
        "log_files": [],
        "next_request": (
            "请确认参数：" + ", ".join(value.get("ambiguous_parameters") or [])
            + "。候选依据与风险见下方；请在 workflow.local.conf 填写选定值后重新执行发现。"
            if value.get("status") == "needs_confirmation"
            else ("请按以下阻塞原因补充工况、参数或来源证据后重新执行发现；不能确定的参数请明确标为待确认。"
                  if value.get("status") == "blocked" and destination == "human" else "")
        ),
        "run_command": "",
        "timeout_seconds": 0,
    }
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": "",
            "from": role,
            "to": destination,
            "kind": "force_coeffs_discovery",
            **payload,
        },
    )
    append_history(case_dir, role, payload, destination=destination)


def _record_configuration(
    case_dir: Path, task_id: str, result: dict[str, Any]
) -> None:
    configuration = result["configuration"] or {}
    payload = {
        "status": result["status"],
        "summary": result["summary"],
        "details": ["forceCoeffs 参数已通过 analyzer 提取、writer 审核和编排器校验。"],
        "files_changed": ["system/controlDict"] if configuration.get("changed") else [],
        "commands": [],
        "log_files": [configuration["log_file"]] if configuration.get("log_file") else [],
        "next_request": (
            "等待 forceCoeffs 输出后执行时间步审查。"
            if configuration.get("changed")
            else ""
        ),
        "run_command": "",
        "timeout_seconds": 0,
    }
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": "",
            "from": "orchestrator",
            "to": "human",
            "kind": "force_coeffs_configured",
            **payload,
        },
    )
    append_history(case_dir, "orchestrator", payload, destination="human")


def _blocked(summary: str) -> dict[str, Any]:
    return {
        "status": "blocked",
        "summary": summary,
        "patches": [],
        "rho_inf": None,
        "u_inf": None,
        "area_ref": None,
        "length_ref": None,
        "center": None,
        "lift_direction": None,
        "drag_direction": None,
        "pitch_axis": None,
        "confidence": "low",
        "evidence": [],
        "calculations": [],
        "risks": [summary],
        "ambiguous_parameters": [],
        "candidates": [],
    }

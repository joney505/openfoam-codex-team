from __future__ import annotations

from .resources import schema_path
from .locking import serialized_case

import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .agent_status import write_agent_status
from .codex_backend import CodexCliBackend, CodexInvocationError
from .force_coeffs import (
    collect_force_coeff_metrics,
    detect_force_coeffs_capability,
    ensure_force_coeffs,
)
from .guard import RunnerGuard
from .log_policy import workflow_log_dir
from .prompts import CHINESE_OUTPUT_REQUIREMENT
from .run_store import RunStore
from .solver_evidence import collect_solver_evidence, find_solver_log
from .storage import append_event, append_history, case_paths, load_config, now_iso

SCALAR_KEYS = ("deltaT", "adjustTimeStep", "maxCo", "maxDeltaT")
@serialized_case
def review_timestep(
    case_dir: Path, *args: Any, **kwargs: Any
) -> Dict[str, Any]:
    case_dir = case_dir.resolve()
    lock_path = case_paths(case_dir)["runtime"] / "timestep-tuning.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("该算例已有时间步调优请求正在执行。") from exc
        try:
            return _review_timestep(case_dir, *args, **kwargs)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _review_timestep(
    case_dir: Path,
    run_id: Optional[str] = None,
    *,
    apply: bool = False,
    fixed_max_co: Optional[float] = None,
    fixed_delta_t: Optional[float] = None,
    window_steps: int = 200,
    min_max_co: float = 0.05,
    max_max_co: float = 0.8,
    max_increase_factor: float = 1.2,
    verify_steps: int = 50,
    verify_timeout: int = 600,
    auto_verify: bool = True,
    auto_rollback: bool = True,
    model: Optional[str] = None,
    backend: Optional[CodexCliBackend] = None,
    spawn_verifier: bool = True,
    force_coeffs_options: Optional[Dict[str, Any]] = None,
    force_reference_override: bool = False,
) -> Dict[str, Any]:
    _validate_options(
        fixed_max_co,
        fixed_delta_t,
        window_steps,
        min_max_co,
        max_max_co,
        max_increase_factor,
        verify_steps,
        verify_timeout,
        force_reference_override,
    )
    store = RunStore(case_dir)
    run = _select_active_run(store, run_id)
    pending = latest_pending_adjustment(case_dir, run["run_id"])
    force_state = _prepare_force_coeffs(
        case_dir, run["run_id"], force_coeffs_options, pending
    )
    log_path = detect_solver_log(case_dir)
    start_offset = int(pending["log_offset"]) if pending else None
    metrics = parse_solver_log(log_path, window_steps, start_offset=start_offset)
    metrics["flow_model"] = _detect_flow_model(case_dir)
    metrics["solver_timestep_capability"] = detect_timestep_capability(case_dir)
    if force_state.get("metrics"):
        metrics["force_coeffs"] = force_state["metrics"]
    control_path = case_dir / "system" / "controlDict"
    current = read_timestep_controls(control_path)
    metrics["current_controls"] = current
    mode = "verify" if pending else "review"
    human = _human_directive(fixed_max_co, fixed_delta_t)
    reference_evidence = collect_timestep_reference_evidence(case_dir)
    deterministic_risks = assess_risks(metrics, pending)
    review_id = str(uuid.uuid4())
    schema = schema_path("timestep_result")
    if backend is None:
        backend = CodexCliBackend(schema_path=schema, model=model)
    request = {
        "review_id": review_id,
        "mode": mode,
        "run_id": run["run_id"],
        "log_file": str(log_path.relative_to(case_dir)),
        "current_controls": current,
        "metrics": metrics,
        "previous_adjustment": pending,
        "deterministic_risks": deterministic_risks,
        "human_directive": human,
        "reference_evidence": reference_evidence,
        "force_reference_override": force_reference_override,
        "force_coeffs": force_state,
        "limits": {
            "min_max_co": min_max_co,
            "max_max_co": max_max_co,
            "max_increase_factor": max_increase_factor,
        },
    }
    append_event(
        case_dir,
        {
            "task_id": review_id,
            "run_id": run["run_id"],
            "from": "human" if human else "orchestrator",
            "to": "analyzer",
            "kind": "timestep_review_requested",
            "status": "submitted",
            "summary": json.dumps(request, ensure_ascii=False, separators=(",", ":")),
        },
    )
    write_agent_status(
        case_dir,
        task_id=review_id,
        run_id=run["run_id"],
        phase="waiting_for_agent",
        current_agent="analyzer",
        previous_agent="human" if human else "orchestrator",
        waiting_for="analyzer 返回时间步审查意见",
        summary=f"正在审查运行中算例的时间步设置（{mode}）。",
        worker_pid=os.getpid(),
    )
    analyzer = _invoke_analyzer(backend, case_dir, request)
    write_agent_status(
        case_dir,
        task_id=review_id,
        run_id=run["run_id"],
        phase="processing_result",
        current_agent="analyzer",
        waiting_for="编排器校验时间步建议",
        summary="已收到 analyzer 的时间步审查结果。",
        worker_pid=os.getpid(),
    )
    analyzer.pop("_trace_commands", None)
    analyzer = validate_recommendation(
        analyzer,
        current,
        pending,
        human,
        deterministic_risks,
        min_max_co,
        max_max_co,
        max_increase_factor,
        force_reference_override,
        metrics["solver_timestep_capability"],
        reference_evidence,
    )
    _record_agent_result(case_dir, review_id, run["run_id"], "analyzer", analyzer)
    result: Dict[str, Any] = {
        "review_id": review_id,
        "run_id": run["run_id"],
        "mode": mode,
        "log_file": str(log_path.relative_to(case_dir)),
        "metrics": metrics,
        "recommendation": analyzer,
        "applied": False,
        "verifier_pid": None,
        "force_coeffs": force_state,
    }
    if pending:
        result["previous_review_id"] = pending["review_id"]
    if mode == "verify" and analyzer["action"] == "keep":
        result["verification"] = "passed"
    elif pending and human:
        result["previous_verification"] = "superseded"
    if not apply or analyzer["action"] == "keep" or analyzer["status"] == "blocked":
        append_timestep_record(case_dir, {**result, "timestamp": now_iso()})
        _publish_timestep_wait(case_dir, review_id, run["run_id"], "analyzer", analyzer)
        return result

    write_agent_status(
        case_dir,
        task_id=review_id,
        run_id=run["run_id"],
        phase="waiting_for_agent",
        current_agent="writer",
        previous_agent="analyzer",
        waiting_for="writer 审核时间步修改建议",
        summary=analyzer["summary"],
        worker_pid=os.getpid(),
    )
    writer = _invoke_writer_approval(backend, case_dir, request, analyzer)
    write_agent_status(
        case_dir,
        task_id=review_id,
        run_id=run["run_id"],
        phase="processing_result",
        current_agent="writer",
        previous_agent="analyzer",
        waiting_for="编排器校验 writer 审核结果",
        summary="已收到 writer 的时间步修改审核结果。",
        worker_pid=os.getpid(),
    )
    writer.pop("_trace_commands", None)
    writer = validate_writer_approval(writer, analyzer)
    _record_agent_result(case_dir, review_id, run["run_id"], "writer", writer)
    if writer["status"] not in {"apply_approved", "rollback_approved"}:
        result["writer"] = writer
        append_timestep_record(case_dir, {**result, "timestamp": now_iso()})
        _publish_timestep_wait(case_dir, review_id, run["run_id"], "writer", writer)
        return result

    if read_timestep_controls(control_path) != current:
        raise ValueError("审核期间时间步设置已变化，拒绝覆盖；请重新审查。")
    snapshot = apply_recommendation(case_dir, review_id, analyzer, pending)
    result.update(
        {
            "writer": writer,
            "applied": True,
            "rollback_snapshot": snapshot,
            "log_offset": log_path.stat().st_size,
            "controls_before": current,
            "controls_after": read_timestep_controls(control_path),
            "verification": "pending" if analyzer["action"] != "rollback" else "rolled_back",
            "auto_rollback": auto_rollback,
        }
    )
    force_metrics = force_state.get("metrics") or {}
    if force_metrics.get("status") == "available":
        result["force_coeff_log_file"] = force_metrics["file"]
        result["force_coeff_log_offset"] = force_metrics["file_size"]
    append_timestep_record(case_dir, {**result, "timestamp": now_iso()})
    _record_application(case_dir, review_id, run["run_id"], analyzer, result)
    if auto_verify and analyzer["action"] != "rollback" and spawn_verifier:
        result["verifier_pid"] = spawn_timestep_verifier(
            case_dir,
            run["run_id"],
            review_id,
            verify_steps,
            verify_timeout,
            window_steps,
            min_max_co,
            max_max_co,
            max_increase_factor,
            model,
            auto_rollback,
            force_coeffs_options,
        )
        append_timestep_record(case_dir, {**result, "timestamp": now_iso()})
    _publish_timestep_wait(case_dir, review_id, run["run_id"], "writer", writer)
    return result


def _publish_timestep_wait(
    case_dir: Path,
    review_id: str,
    run_id: str,
    previous_agent: str,
    result: Dict[str, Any],
) -> None:
    needs_human = result.get("status") == "blocked"
    write_agent_status(
        case_dir,
        task_id=review_id,
        run_id=run_id,
        phase="waiting_for_human" if needs_human else "waiting_for_run",
        previous_agent=previous_agent,
        next_agent="human" if needs_human else "analyzer",
        waiting_for=(
            "人类检查时间步审查错误；OpenFOAM 计算仍可能继续"
            if needs_human
            else "OpenFOAM 继续计算或产生时间步验证窗口"
        ),
        summary=result.get("summary", "时间步审查已结束，计算继续运行。"),
    )


def verify_timestep(
    case_dir: Path,
    run_id: str,
    review_id: str,
    *,
    verify_steps: int,
    verify_timeout: int,
    window_steps: int,
    min_max_co: float,
    max_max_co: float,
    max_increase_factor: float,
    model: Optional[str],
    auto_rollback: bool,
    force_coeffs_options: Optional[Dict[str, Any]] = None,
    backend: Optional[CodexCliBackend] = None,
) -> Dict[str, Any]:
    original = find_timestep_record(case_dir, review_id)
    log_path = case_dir / original["log_file"]
    observed_steps = wait_for_log_steps(
        log_path,
        int(original["log_offset"]),
        verify_steps,
        verify_timeout,
        store=RunStore(case_dir),
        run_id=run_id,
    )
    if observed_steps < 3:
        reason = (
            f"复查窗口只新增 {observed_steps} 个完整时间步；至少需要 3 个，"
            "本次未判断稳定性，也未回滚。"
        )
        result = {
            "review_id": str(uuid.uuid4()),
            "previous_review_id": review_id,
            "run_id": run_id,
            "mode": "verify",
            "verification": "blocked",
            "observed_steps": observed_steps,
            "applied": False,
            "summary": reason,
            "timestamp": now_iso(),
        }
        append_timestep_record(case_dir, result)
        _record_verification_blocked(case_dir, result)
        return result
    return review_timestep(
        case_dir,
        run_id,
        apply=auto_rollback,
        window_steps=window_steps,
        min_max_co=min_max_co,
        max_max_co=max_max_co,
        max_increase_factor=max_increase_factor,
        verify_steps=verify_steps,
        verify_timeout=verify_timeout,
        auto_verify=False,
        auto_rollback=auto_rollback,
        model=model,
        backend=backend,
        spawn_verifier=False,
        force_coeffs_options=force_coeffs_options,
    )


def detect_solver_log(case_dir: Path) -> Path:
    return find_solver_log(case_dir)


def parse_solver_log(
    path: Path, window_steps: int = 200, start_offset: Optional[int] = None
) -> Dict[str, Any]:
    evidence = collect_solver_evidence(
        path,
        target_steps=window_steps,
        start_offset=start_offset,
    )
    metrics = dict(evidence["summary"])
    if metrics["steps"] < 3:
        raise ValueError("求解日志中可解析的完整时间步少于 3 个，暂不允许调整。")
    metrics.update(
        {
            "fatal_markers": evidence["fatal_markers"],
            "log_size": evidence["log"]["size_bytes"],
            "coverage": evidence["coverage"],
        }
    )
    return metrics


def collect_timestep_reference_evidence(
    case_dir: Path, *, max_files: int = 40, max_total_chars: int = 131072
) -> List[Dict[str, Any]]:
    """Load bounded, machine-readable reader evidence relevant to timestep settings."""
    records: List[Dict[str, Any]] = []
    remaining = max_total_chars
    evidence_dir = case_paths(case_dir)["evidence"]
    if not evidence_dir.is_dir():
        return records
    paths = sorted(
        evidence_dir.glob("*.json"),
        key=lambda item: item.stat().st_mtime_ns,
        reverse=True,
    )[:max_files]
    pattern = re.compile(
        r"(?:delta\s*t|deltaT|time\s*step|时间步|maxCo|Courant|库朗)", re.I
    )
    for path in paths:
        if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("schema") != "openfoam-reader-evidence/v1":
            continue
        entries: List[str] = []
        for key in ("request_or_discovery", "data_or_evidence", "source_analysis"):
            entries.extend(
                str(item)
                for item in payload.get(key, [])
                if pattern.search(str(item))
            )
        if not entries:
            continue
        record = {
            "evidence_file": str(path.relative_to(case_dir)),
            "summary": str(payload.get("summary", "")),
            "entries": entries,
            "candidate_values": _extract_timestep_candidates(entries),
        }
        encoded = json.dumps(record, ensure_ascii=False)
        if len(encoded) > remaining:
            break
        records.append(record)
        remaining -= len(encoded)
    return records


def _extract_timestep_candidates(entries: List[str]) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    patterns = (
        (
            "deltaT",
            re.compile(
                r"(?:delta\s*t|deltaT|time\s*step|时间步)[^0-9+\-]{0,32}"
                r"([0-9.]+(?:[eE][+\-]?\d+)?)\s*(s|秒)?",
                re.I,
            ),
        ),
        (
            "maxCo",
            re.compile(
                r"(?:maxCo|Courant|库朗)[^0-9+\-]{0,32}"
                r"([0-9.]+(?:[eE][+\-]?\d+)?)",
                re.I,
            ),
        ),
    )
    for entry in entries:
        for quantity, pattern in patterns:
            for match in pattern.finditer(entry):
                try:
                    value = float(match.group(1))
                except ValueError:
                    continue
                if value > 0:
                    candidates.append(
                        {
                            "quantity": quantity,
                            "value": value,
                            "unit": "s" if quantity == "deltaT" else None,
                        }
                    )
    return candidates


def detect_timestep_capability(case_dir: Path) -> Dict[str, Any]:
    """Determine whether a custom solver actually applies maxCo to deltaT."""
    control = case_dir / "system" / "controlDict"
    application = ""
    if control.is_file() and not control.is_symlink():
        values = _top_level_values(control.read_text(encoding="utf-8", errors="replace"), "application")
        if len(values) == 1:
            application = values[0]
    try:
        solver_library = Path(load_config(case_dir)["solver_library"])
    except (OSError, ValueError, json.JSONDecodeError):
        solver_library = case_dir.parent / "localSolver"
    source_roots = [solver_library / "solvers", solver_library / "src"]
    candidates: List[Path] = []
    for source_root in source_roots:
        if source_root.is_dir() and not source_root.is_symlink():
            for path in source_root.rglob("*.C"):
                if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
                    continue
                if application and application.lower() in path.name.lower():
                    candidates.append(path)
                if len(candidates) >= 200:
                    break
        if len(candidates) >= 200:
            break
    matched_source = None
    source_text = ""
    scanned_bytes = 0
    for path in candidates:
        if scanned_bytes + path.stat().st_size > 16 * 1024 * 1024:
            break
        text = path.read_text(encoding="utf-8", errors="replace")
        scanned_bytes += path.stat().st_size
        if not application or application in text or application.lower() in path.name.lower():
            matched_source = path
            source_text = text
            break
    patterns = (r"setDeltaT\.H", r"runTime\s*\.\s*setDeltaT\s*\(", r"setDeltaT\s*\(")
    adaptive = any(re.search(pattern, source_text) for pattern in patterns)
    if matched_source is not None:
        return {
            "application": application or None,
            "set_max_co": "supported",
            "adaptive_update_detected": adaptive,
            "support_basis": "static_source" if adaptive else "custom_solver_default",
            "source": "localSolver/" + str(matched_source.relative_to(solver_library)),
            "reason": (
                "custom solver source applies adaptive deltaT"
                if adaptive
                else "custom solver defaults to maxCo support; runtime deltaT verification is required"
            ),
        }
    return {
        "application": application or None,
        "set_max_co": "unknown",
        "source": None,
        "reason": "matching custom solver source was not available for static inspection",
    }


def assess_risks(metrics: Dict[str, Any], pending: Optional[Dict[str, Any]]) -> List[str]:
    risks: List[str] = []
    if metrics["fatal_markers"]:
        risks.append("fatal_marker_detected")
    if (metrics.get("residual_trend_ratio") or 0) > 3:
        risks.append("residuals_growing")
    if (metrics.get("continuity_peak") or 0) > 1e-6:
        risks.append("continuity_error_high")
    target = None
    if pending:
        target = pending.get("controls_after", {}).get("maxCo")
    if target and (metrics.get("max_co_peak") or 0) > float(target) * 1.2:
        risks.append("courant_overshoot")
    before = (pending or {}).get("metrics", {})
    if pending and pending.get("recommendation", {}).get("action") in {
        "set_max_co",
        "set_delta_t",
    }:
        old_dt = before.get("delta_t_median")
        new_dt = metrics.get("delta_t_median")
        controls = metrics.get("current_controls") or (pending or {}).get("controls_after", {})
        limited_by_max_dt = (
            controls.get("maxDeltaT") and new_dt
            and float(new_dt) >= float(controls["maxDeltaT"]) * 0.99
        )
        if not limited_by_max_dt and old_dt and new_dt and abs(float(new_dt) - float(old_dt)) <= max(
            abs(float(old_dt)) * 1e-9, 1e-15
        ):
            risks.append("effective_timestep_unchanged")
    old_residual = before.get("residual_median")
    new_residual = metrics.get("residual_median")
    if old_residual and new_residual and new_residual > old_residual * 5:
        risks.append("residuals_worse_than_baseline")
    if metrics.get("turbulence_bounding_warnings", 0) > 10:
        risks.append("turbulence_fields_bounded")
    lagrangian = metrics.get("lagrangian") or {}
    if lagrangian.get("tracking_failure_markers"):
        risks.append("lagrangian_tracking_failure")
    force = metrics.get("force_coeffs") or {}
    if force.get("non_finite"):
        risks.append("force_coefficients_non_finite")
    if max(force.get("cd_peak_abs") or 0, force.get("cl_peak_abs") or 0) > 1e4:
        risks.append("force_coefficients_extreme")
    old_force = before.get("force_coeffs") or {}
    if force.get("samples", 0) >= 10 and old_force.get("samples", 0) >= 10:
        old_cd = abs(float(old_force.get("cd_mean") or 0))
        new_cd = abs(float(force.get("cd_mean") or 0))
        if old_cd > 0.05 and new_cd > old_cd * 5:
            risks.append("mean_drag_worse_than_baseline")
        old_cl_rms = float(old_force.get("cl_rms") or 0)
        new_cl_rms = float(force.get("cl_rms") or 0)
        if old_cl_rms > 0.01 and new_cl_rms > old_cl_rms * 5:
            risks.append("lift_oscillation_worse_than_baseline")
    return risks


def _prepare_force_coeffs(
    case_dir: Path,
    run_id: str,
    options: Optional[Dict[str, Any]],
    pending: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    if not options or not options.get("review", False):
        return {"status": "disabled"}
    capability = detect_force_coeffs_capability()
    state: Dict[str, Any] = {
        "status": "supported" if capability["supported"] else "unsupported",
        "capability": capability,
    }
    if not capability["supported"]:
        return state
    if options.get("configure", False):
        configuration = ensure_force_coeffs(
            case_dir,
            capability,
            patches=options.get("patches") or [],
            rho_inf=float(options.get("rho_inf") or 0),
            u_inf=float(options.get("u_inf") or 0),
            area_ref=float(options.get("area_ref") or 0),
            length_ref=float(options.get("length_ref") or 0),
            center_of_rotation=options.get("center_of_rotation") or [],
            lift_direction=options.get("lift_direction") or [],
            drag_direction=options.get("drag_direction") or [],
            pitch_axis=options.get("pitch_axis") or [],
            write_interval=int(options.get("write_interval") or 0),
        )
        state["configuration"] = configuration
        if configuration.get("changed"):
            _record_force_coeffs_configuration(case_dir, run_id, configuration)
    preferred = pending.get("force_coeff_log_file") if pending else None
    start_offset = pending.get("force_coeff_log_offset") if pending else None
    try:
        state["metrics"] = collect_force_coeff_metrics(
            case_dir,
            int(options.get("window_samples") or 200),
            preferred_file=preferred,
            start_offset=int(start_offset) if start_offset is not None else None,
            u_inf=float(options["u_inf"]) if options.get("u_inf") else None,
            length_ref=(
                float(options["length_ref"]) if options.get("length_ref") else None
            ),
        )
    except (OSError, ValueError) as exc:
        state["metrics"] = {
            "status": "invalid_output",
            "samples": 0,
            "error": str(exc),
        }
    return state


def read_timestep_controls(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    result: Dict[str, Any] = {}
    for key in SCALAR_KEYS:
        matches = _top_level_values(text, key)
        if len(matches) != 1:
            raise ValueError(f"controlDict 必须且只能包含一个顶层 {key} 条目。")
        value = matches[0].strip()
        result[key] = value if key == "adjustTimeStep" else float(value)
    if result["adjustTimeStep"].lower() not in {"yes", "true", "no", "false"}:
        raise ValueError("adjustTimeStep 必须为 yes/no 或 true/false。")
    return result


def apply_recommendation(
    case_dir: Path,
    review_id: str,
    recommendation: Dict[str, Any],
    pending: Optional[Dict[str, Any]],
) -> str:
    control = case_dir / "system" / "controlDict"
    snapshots = case_paths(case_dir)["task"] / "timestep-snapshots"
    snapshots.mkdir(exist_ok=True)
    if recommendation["action"] == "rollback":
        rollback_source = (pending or {}).get("rollback_snapshot") or (pending or {}).get(
            "snapshot"
        )
        if not rollback_source:
            raise ValueError("没有可用于回滚的时间步快照。")
        source = case_dir / rollback_source
        if not source.is_file() or source.is_symlink():
            raise ValueError("时间步回滚快照不存在或不安全。")
        snapshot = snapshots / f"{review_id}.before.controlDict"
        shutil.copy2(control, snapshot)
        before = read_timestep_controls(source)
        after = (pending or {}).get("controls_after")
        if not after:
            raise ValueError("旧记录缺少调整后字段，无法安全回滚；请人工核对。")
        current = read_timestep_controls(control)
        text = control.read_text(encoding="utf-8")
        changed = [key for key in SCALAR_KEYS if before[key] != after[key]]
        for key in changed:
            if current[key] != after[key]:
                raise ValueError(f"时间步回滚冲突：{key} 已被其他操作修改。")
            text = _replace_scalar(text, key, str(before[key]))
        _replace_control_dict(case_dir, text, review_id)
        return str(snapshot.relative_to(case_dir))
    snapshot = snapshots / f"{review_id}.before.controlDict"
    shutil.copy2(control, snapshot)
    text = control.read_text(encoding="utf-8")
    if recommendation["action"] == "set_max_co":
        text = _replace_scalar(text, "adjustTimeStep", "yes")
        text = _replace_scalar(text, "maxCo", _format_number(recommendation["max_co"]))
    elif recommendation["action"] == "set_delta_t":
        text = _replace_scalar(text, "adjustTimeStep", "no")
        text = _replace_scalar(text, "deltaT", _format_number(recommendation["delta_t"]))
    else:
        raise ValueError(f"不支持的时间步动作：{recommendation['action']}")
    try:
        _replace_control_dict(case_dir, text, review_id)
    except Exception:
        shutil.copy2(snapshot, control)
        raise
    return str(snapshot.relative_to(case_dir))


def validate_recommendation(
    result: Dict[str, Any],
    current: Dict[str, Any],
    pending: Optional[Dict[str, Any]],
    human: Optional[Dict[str, Any]],
    risks: List[str],
    min_max_co: float,
    max_max_co: float,
    max_increase_factor: float,
    force_reference_override: bool = False,
    solver_capability: Optional[Dict[str, Any]] = None,
    reference_evidence: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    action = result.get("action")
    if human:
        action = human["action"]
        result["action"] = action
        result["max_co"] = human.get("max_co")
        result["delta_t"] = human.get("delta_t")
        result["status"] = "proposal_ready"
        result["evidence"] = list(result.get("evidence") or []) + [
            "采用人类固定时间步指令；其优先级高于效率建议。"
        ]
    reference = result.get("reference_constraint") or {
        "status": "none",
        "quantity": None,
        "value": None,
        "unit": None,
        "applicability": "uncertain",
        "source_path": None,
        "source_location": None,
    }
    result["reference_constraint"] = reference
    deterministic_candidates = [
        candidate
        for record in (reference_evidence or [])
        for candidate in record.get("candidate_values", [])
    ]
    unique_candidates = {
        (item.get("quantity"), float(item.get("value")))
        for item in deterministic_candidates
        if item.get("quantity") in {"deltaT", "maxCo"} and item.get("value")
    }
    if unique_candidates and reference.get("status") == "none":
        reference.update(
            status="conflicting" if len(unique_candidates) > 1 else "ambiguous",
            applicability="uncertain",
        )
        result["evidence"] = list(result.get("evidence") or []) + [
            "reader 证据含时间步数值候选，但 analyzer 未完成适用性判定；按不确定约束处理。"
        ]
    reference_blocks = reference.get("status") in {"ambiguous", "conflicting"} or (
        reference.get("status") == "explicit"
        and reference.get("applicability") == "applicable"
    )
    if (
        reference_blocks
        and action not in {"keep", "rollback"}
        and not force_reference_override
    ):
        quantity = reference.get("quantity")
        value = reference.get("value")
        matches_reference = (
            reference.get("status") == "explicit"
            and (
                (
                    action == "set_delta_t"
                    and quantity == "deltaT"
                    and result.get("delta_t") == value
                )
                or (
                    action == "set_max_co"
                    and quantity == "maxCo"
                    and result.get("max_co") == value
                )
            )
        )
        if not matches_reference:
            result.update(
                {
                    "status": "blocked",
                    "action": "keep",
                    "max_co": None,
                    "delta_t": None,
                    "risk_level": "high",
                }
            )
            result["evidence"] = list(result.get("evidence") or []) + [
                "文献时间步约束明确、存在冲突或适用性不确定；未获得强制绕过授权，拒绝调整。"
            ]
            return result
    if pending and risks and action != "rollback":
        result.update(
            {
                "status": "rollback_proposed",
                "action": "rollback",
                "max_co": None,
                "delta_t": None,
                "risk_level": "critical" if "fatal_marker_detected" in risks else "high",
            }
        )
        result["evidence"] = list(result.get("evidence") or []) + risks
        action = "rollback"
    elif pending and not human and action not in {"keep", "rollback"}:
        result.update(
            {
                "status": "keep",
                "action": "keep",
                "max_co": None,
                "delta_t": None,
            }
        )
        result["evidence"] = list(result.get("evidence") or []) + [
            "复查阶段未发现确定性恶化，不叠加新的时间步调整。"
        ]
        action = "keep"
    if action == "set_max_co":
        value = result.get("max_co")
        if value is None or not min_max_co <= float(value) <= max_max_co:
            raise ValueError("analyzer 建议的 maxCo 超出允许范围。")
        current_value = float(current["maxCo"])
        if (solver_capability or {}).get("set_max_co") == "unsupported":
            result.update(
                status="blocked", action="keep", max_co=None, delta_t=None, risk_level="high"
            )
            result["evidence"] = list(result.get("evidence") or []) + [
                "求解器源码未调用自适应时间步更新；修改 maxCo 不会改变有效时间步，请固定 deltaT。"
            ]
            return result
        if float(value) > current_value * max_increase_factor and not human:
            result["max_co"] = current_value * max_increase_factor
            result["evidence"] = list(result.get("evidence") or []) + [
                "编排器已将单次增幅限制为配置的最大倍数。"
            ]
        result["delta_t"] = None
    elif action == "set_delta_t":
        if result.get("delta_t") is None or float(result["delta_t"]) <= 0:
            raise ValueError("analyzer 建议的 deltaT 无效。")
        result["max_co"] = None
    elif action == "rollback":
        if not pending:
            raise ValueError("analyzer 建议回滚，但不存在待验证的调整。")
        result["max_co"] = None
        result["delta_t"] = None
        result["status"] = "rollback_proposed"
    elif action == "keep":
        result["max_co"] = None
        result["delta_t"] = None
        result["status"] = "keep"
    else:
        raise ValueError(f"analyzer 返回未知动作：{action}")
    adaptive = str(current["adjustTimeStep"]).lower() in {"yes", "true"}
    if (
        action == "set_max_co"
        and adaptive
        and abs(float(result["max_co"]) - float(current["maxCo"])) <= 1e-15
    ):
        result.update(status="keep", action="keep", max_co=None, delta_t=None)
        result["evidence"] = list(result.get("evidence") or []) + ["目标 maxCo 与当前有效设置相同，未创建快照。"]
    elif (
        action == "set_delta_t"
        and not adaptive
        and abs(float(result["delta_t"]) - float(current["deltaT"])) <= 1e-15
    ):
        result.update(status="keep", action="keep", max_co=None, delta_t=None)
        result["evidence"] = list(result.get("evidence") or []) + ["目标 deltaT 与当前有效设置相同，未创建快照。"]
    return result


def validate_writer_approval(
    writer: Dict[str, Any], recommendation: Dict[str, Any]
) -> Dict[str, Any]:
    expected = "rollback_approved" if recommendation["action"] == "rollback" else "apply_approved"
    if writer.get("status") != expected or writer.get("action") != recommendation["action"]:
        writer["status"] = "blocked"
        writer["summary"] = "writer 未确认 analyzer 的精确时间步动作，未修改 controlDict。"
        return writer
    for key in ("max_co", "delta_t"):
        if writer.get(key) != recommendation.get(key):
            writer["status"] = "blocked"
            writer["summary"] = "writer 返回值与 analyzer 建议不一致，未修改 controlDict。"
            return writer
    return writer


def latest_pending_adjustment(case_dir: Path, run_id: str) -> Optional[Dict[str, Any]]:
    records = read_timestep_records(case_dir)
    closed = {
        record.get("previous_review_id")
        for record in records
        if record.get("verification") in {"passed", "rolled_back", "superseded"}
        or record.get("previous_verification") == "superseded"
    }
    for record in reversed(records):
        if (
            record.get("run_id") == run_id
            and record.get("applied")
            and record.get("verification") == "pending"
            and record.get("review_id") not in closed
        ):
            return record
    return None


def append_timestep_record(case_dir: Path, record: Dict[str, Any]) -> None:
    path = case_paths(case_dir)["task"] / "timestep-tuning.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def read_timestep_records(case_dir: Path) -> List[Dict[str, Any]]:
    path = case_paths(case_dir)["task"] / "timestep-tuning.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def find_timestep_record(case_dir: Path, review_id: str) -> Dict[str, Any]:
    for record in reversed(read_timestep_records(case_dir)):
        if record.get("review_id") == review_id:
            return record
    raise KeyError(f"Unknown timestep review_id: {review_id}")


def wait_for_log_steps(
    path: Path,
    offset: int,
    steps: int,
    timeout_seconds: int,
    *,
    store: Optional[RunStore] = None,
    run_id: Optional[str] = None,
) -> int:
    deadline = time.monotonic() + timeout_seconds
    observed = 0
    while time.monotonic() < deadline:
        if path.is_file():
            size = path.stat().st_size
            if size < offset:
                return 0
            with path.open("rb") as stream:
                stream.seek(offset)
                observed = stream.read().count(b"\nTime = ")
                if observed >= steps:
                    return observed
        if store is not None and run_id is not None:
            try:
                if store.get(run_id)["status"] != "running":
                    return observed
            except KeyError:
                return observed
        time.sleep(5)
    if path.is_file() and path.stat().st_size >= offset:
        with path.open("rb") as stream:
            stream.seek(offset)
            observed = stream.read().count(b"\nTime = ")
    return observed


def spawn_timestep_verifier(
    case_dir: Path,
    run_id: str,
    review_id: str,
    verify_steps: int,
    verify_timeout: int,
    window_steps: int,
    min_max_co: float,
    max_max_co: float,
    max_increase_factor: float,
    model: Optional[str],
    auto_rollback: bool,
    force_coeffs_options: Optional[Dict[str, Any]],
) -> int:
    runtime = case_paths(case_dir)["runtime"]
    log = runtime / f"timestep-verifier-{review_id}.log"
    command = [
        sys.executable,
        "-m",
        "openfoam_team.timestep_worker",
        "--case",
        str(case_dir),
        "--run-id",
        run_id,
        "--review-id",
        review_id,
        "--verify-steps",
        str(verify_steps),
        "--verify-timeout",
        str(verify_timeout),
        "--window-steps",
        str(window_steps),
        "--min-max-co",
        str(min_max_co),
        "--max-max-co",
        str(max_max_co),
        "--max-increase-factor",
        str(max_increase_factor),
    ]
    if model:
        command.extend(["--model", model])
    if auto_rollback:
        command.append("--auto-rollback")
    if force_coeffs_options:
        command.extend(
            [
                "--force-coeffs-options",
                json.dumps(force_coeffs_options, ensure_ascii=False, separators=(",", ":")),
            ]
        )
    with log.open("a", encoding="utf-8") as stream:
        process = subprocess.Popen(
            command,
            cwd=case_dir,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return process.pid


def _invoke_analyzer(
    backend: CodexCliBackend, case_dir: Path, request: Dict[str, Any]
) -> Dict[str, Any]:
    prompt = f"""
{CHINESE_OUTPUT_REQUIREMENT}

你是 OpenFOAM 工作流中的 analyzer，只读分析运行中的求解日志指标，绝对不得修改文件或执行计算。
根据下列 JSON 决定 keep、set_max_co、set_delta_t 或 rollback。Courant 数只能证明稳定性约束之一，
若 force_coeffs.metrics 可用，应比较 Cd 均值、Cl RMS、峰值、频率和 Strouhal 估计；瞬态发展段或
LES 不得逐点比较相位，也不得声称单个窗口已经证明时间步独立性。人类固定指令必须优先采用；
若 verify 模式出现确定性风险，必须建议 rollback。输出严格匹配 schema。

分析原则：
1. laminar、RAS 和 LES 都必须审查载流相 Courant 数、残差趋势、连续性误差和迭代成本，禁止把
   是否存在湍流模型当作启用条件。
2. RAS 额外检查 k、epsilon、omega、nut 等场的残差和 bounding 警告；LES 额外关注亚格子场、
   统计窗口和频谱，不能以瞬时轨迹逐点重合作为通过条件。
3. lagrangian.detected=true 时，载流相 Courant 数不足以证明颗粒稳定；还要检查颗粒 Courant 数、
   parcel 数量/质量收支、丢失颗粒、跟踪失败和双向耦合导致的残差尖峰。出口逸出、壁面捕集和
   注入可能是物理边界行为，不得仅凭 parcel 数量变化判为错误。
4. 未输出某项指标时明确标记证据不足，不得虚构该指标或以其他模型的经验阈值替代。
5. reference_evidence 来自 reader 的机器可读证据。必须在 reference_constraint 中判断其数值、
   单位和当前算例适用性；明确且适用的值视为硬约束，冲突或不确定时不得自动调优。
6. 自定义求解器默认允许 set_max_co；adaptive_update_detected=false 表示静态源码未确认更新路径，
   不是拒绝条件，但必须依赖修改后连续 Time 记录的差值验证实际效果。unknown 必须明确能力证据不足。
{json.dumps(request, ensure_ascii=False, indent=2)}
""".strip()
    try:
        return backend.invoke("analyzer", case_dir, prompt)
    except (CodexInvocationError, OSError) as exc:
        return {
            "status": "blocked",
            "summary": str(exc),
            "action": "keep",
            "max_co": None,
            "delta_t": None,
            "risk_level": "medium",
            "evidence": [],
            "reference_constraint": {
                "status": "none",
                "quantity": None,
                "value": None,
                "unit": None,
                "applicability": "uncertain",
                "source_path": None,
                "source_location": None,
            },
        }


def _invoke_writer_approval(
    backend: CodexCliBackend,
    case_dir: Path,
    request: Dict[str, Any],
    recommendation: Dict[str, Any],
) -> Dict[str, Any]:
    prompt = f"""
{CHINESE_OUTPUT_REQUIREMENT}

你是 OpenFOAM 工作流中的 writer。本轮只审核 analyzer 的时间步动作，禁止自行编辑任何文件、禁止运行求解器。
若动作及数值与限制一致，原样返回，并使用 status=apply_approved；回滚使用 rollback_approved。
不得改变 action、max_co 或 delta_t。输出严格匹配 schema。
请求：{json.dumps(request, ensure_ascii=False)}
建议：{json.dumps(recommendation, ensure_ascii=False)}
""".strip()
    guard = RunnerGuard(case_dir, [])
    guard.capture()
    try:
        if isinstance(backend, CodexCliBackend):
            result = backend.invoke_read_only("writer", case_dir, prompt)
        else:
            result = backend.invoke("writer", case_dir, prompt)
    except (CodexInvocationError, OSError) as exc:
        result = {
            "status": "blocked",
            "summary": str(exc),
            "action": recommendation["action"],
            "max_co": recommendation.get("max_co"),
            "delta_t": recommendation.get("delta_t"),
            "risk_level": recommendation["risk_level"],
            "evidence": [],
            "reference_constraint": recommendation["reference_constraint"],
        }
    finally:
        violations = guard.restore_violations()
    if violations:
        result["status"] = "blocked"
        result["summary"] = "writer 越权修改文件，编排器已回滚：" + ", ".join(violations)
    return result


def _record_agent_result(
    case_dir: Path,
    task_id: str,
    run_id: str,
    role: str,
    result: Dict[str, Any],
) -> None:
    blocked = result["status"] == "blocked"
    destination = "writer" if role == "analyzer" and result["action"] != "keep" and not blocked else "human"
    details = list(result.get("evidence") or [])
    action = {"keep": "保持当前设置", "reduce": "减小时间步", "increase": "增大时间步",
              "rollback": "回滚设置"}.get(result["action"], result["action"])
    details.append(
        f"时间步建议：{action}；maxCo={result.get('max_co')}（无量纲）；"
        f"deltaT={result.get('delta_t')} s；风险等级={result.get('risk_level', '未提供')}。"
    )
    reference = result.get("reference_constraint") or {}
    if reference:
        labels = {"status": "核验状态", "quantity": "约束物理量", "value": "数值", "unit": "单位",
                  "applicability": "适用性", "source_path": "来源文件", "source_location": "原文位置"}
        details.extend(
            f"文献约束—{labels.get(key, key)}：{value if value is not None else '未提供'}"
            for key, value in reference.items()
        )
    payload = {
        "status": result["status"], "summary": result["summary"], "details": details,
        "files_changed": [], "commands": [], "log_files": [],
        "next_request": (
            "请按以下阻塞原因和证据补充缺失的工况、时间步约束或日志，再重新执行时间步评估；"
            "回复时注明参数值、单位及来源。不确定的约束请明确标为待确认。"
            if blocked else ("writer 请审核以下时间步建议及文献约束。" if destination == "writer" else "")
        ),
        "run_command": "", "timeout_seconds": 0,
    }
    append_event(case_dir, {
        "task_id": task_id, "run_id": run_id, "from": role, "to": destination,
        "kind": "timestep_review", **payload,
    })
    append_history(case_dir, role, payload, destination=destination)


def _record_application(
    case_dir: Path,
    task_id: str,
    run_id: str,
    recommendation: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    rolled_back = recommendation["action"] == "rollback"
    summary = (
        "writer 已按 analyzer 的风险意见回滚 controlDict 时间步设置。"
        if rolled_back
        else "writer 审核通过，编排器已应用受限的 controlDict 时间步设置。"
    )
    files = ["system/controlDict", result["rollback_snapshot"]]
    payload = {
        "status": "rolled_back" if rolled_back else "applied",
        "summary": summary,
        "details": [
            f"action={recommendation['action']}",
            f"controls_before={json.dumps(result['controls_before'], ensure_ascii=False)}",
            f"controls_after={json.dumps(result['controls_after'], ensure_ascii=False)}",
            "rollback_snapshot 仅为修改前回滚备份，求解器始终读取 system/controlDict。",
        ],
        "files_changed": files,
        "commands": [],
        "log_files": [f"log/workflow/timestep-controlDict-{task_id}.log"],
        "next_request": "后台复查调整后的稳定性。" if not rolled_back else "继续使用回滚后的设置。",
        "run_command": "",
        "timeout_seconds": 0,
    }
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": run_id,
            "from": "writer",
            "to": "timestep_verifier" if not rolled_back else "human",
            "kind": "timestep_rolled_back" if rolled_back else "timestep_applied",
            **payload,
        },
    )
    append_history(case_dir, "writer", payload, destination="human" if rolled_back else "timestep_verifier")


def _record_verification_blocked(case_dir: Path, result: Dict[str, Any]) -> None:
    payload = {
        "status": "blocked",
        "summary": result["summary"],
        "details": [
            f"previous_review_id={result['previous_review_id']}",
            f"observed_steps={result['observed_steps']}",
        ],
        "files_changed": [],
        "commands": [],
        "log_files": [],
        "next_request": "计算继续产生至少 3 个新时间步后重新执行时间步评估。",
        "run_command": "",
        "timeout_seconds": 0,
    }
    append_event(
        case_dir,
        {
            "task_id": result["review_id"],
            "run_id": result["run_id"],
            "from": "timestep_verifier",
            "to": "human",
            "kind": "timestep_verification_blocked",
            **payload,
        },
    )
    append_history(case_dir, "timestep_verifier", payload, destination="human")


def _record_force_coeffs_configuration(
    case_dir: Path, run_id: str, configuration: Dict[str, Any]
) -> None:
    task_id = str(uuid.uuid4())
    payload = {
        "status": configuration["status"],
        "summary": "编排器已在能力探测通过后向活动计算热加入 forceCoeffsReview。",
        "details": [
            f"family={configuration['family']}",
            f"version={configuration['version']}",
            "runTimeModifiable=true；计算未停止或重启。",
        ],
        "files_changed": ["system/controlDict"],
        "commands": [],
        "log_files": [configuration["log_file"]],
        "next_request": "等待 postProcessing/forceCoeffsReview 产生至少 3 个样本。",
        "run_command": "",
        "timeout_seconds": 0,
    }
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": run_id,
            "from": "orchestrator",
            "to": "analyzer",
            "kind": "force_coeffs_configured_live",
            **payload,
        },
    )
    append_history(case_dir, "orchestrator", payload, destination="analyzer")


def _select_active_run(store: RunStore, run_id: Optional[str]) -> Dict[str, Any]:
    if run_id:
        run = store.get(run_id)
        if run["status"] != "running":
            raise ValueError(f"run {run_id} 当前状态不是 running。")
        return run
    active = [run for run in store.list(active_only=True) if run["status"] == "running"]
    if len(active) != 1:
        raise ValueError(f"需要且只能存在一个 running 算例；当前数量为 {len(active)}。")
    return active[0]


def _replace_control_dict(case_dir: Path, text: str, review_id: str) -> None:
    control = case_dir / "system" / "controlDict"
    temp = control.with_name(f".controlDict.{review_id}.tmp")
    temp.write_text(text, encoding="utf-8")
    validator = shutil.which("foamDictionary")
    if not validator:
        temp.unlink(missing_ok=True)
        raise RuntimeError("环境中找不到 foamDictionary，拒绝修改运行中的 controlDict。")
    log = workflow_log_dir(case_dir) / f"timestep-controlDict-{review_id}.log"
    with log.open("w", encoding="utf-8") as stream:
        result = subprocess.run(
            [validator, "-expand", str(temp)],
            cwd=case_dir,
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=False,
        )
    if result.returncode != 0:
        temp.unlink(missing_ok=True)
        raise ValueError(f"修改后的 controlDict 语法检查失败，详见 {log.relative_to(case_dir)}。")
    os.chmod(temp, stat.S_IMODE(control.stat().st_mode))
    temp.replace(control)


def _replace_scalar(text: str, key: str, value: str) -> str:
    matches = _top_level_matches(text, key)
    if len(matches) != 1:
        raise ValueError(f"controlDict 必须且只能包含一个顶层 {key} 条目。")
    match = matches[0]
    return text[: match.start(2)] + value + text[match.end(2) :]


def _human_directive(
    fixed_max_co: Optional[float], fixed_delta_t: Optional[float]
) -> Optional[Dict[str, Any]]:
    if fixed_max_co is not None:
        return {"action": "set_max_co", "max_co": fixed_max_co, "delta_t": None}
    if fixed_delta_t is not None:
        return {"action": "set_delta_t", "max_co": None, "delta_t": fixed_delta_t}
    return None


def _validate_options(
    fixed_max_co: Optional[float],
    fixed_delta_t: Optional[float],
    window_steps: int,
    min_max_co: float,
    max_max_co: float,
    max_increase_factor: float,
    verify_steps: int,
    verify_timeout: int,
    force_reference_override: bool = False,
) -> None:
    if fixed_max_co is not None and fixed_delta_t is not None:
        raise ValueError("固定 maxCo 与固定 deltaT 互斥。")
    if fixed_max_co is not None and fixed_max_co <= 0:
        raise ValueError("固定 maxCo 必须大于 0。")
    if fixed_delta_t is not None and fixed_delta_t <= 0:
        raise ValueError("固定 deltaT 必须大于 0。")
    if force_reference_override and (fixed_max_co is None) == (fixed_delta_t is None):
        raise ValueError("强制绕过文献约束时必须且只能提供一个固定 maxCo 或 deltaT。")
    if window_steps < 10 or verify_steps < 3 or verify_timeout < 0:
        raise ValueError("时间步窗口、验证步数或验证超时无效。")
    if not 0 < min_max_co <= max_max_co or max_increase_factor < 1:
        raise ValueError("maxCo 限制配置无效。")


def _top_level_matches(text: str, key: str) -> List[re.Match[str]]:
    pattern = re.compile(rf"^(\s*{re.escape(key)}\s+)([^;]+)(;)")
    matches: List[re.Match[str]] = []
    depth = 0
    for line in text.splitlines(keepends=True):
        code = line.split("//", 1)[0]
        if depth == 0:
            match = pattern.match(line)
            if match:
                matches.append(match)
        depth += code.count("{") - code.count("}")
        if depth < 0:
            raise ValueError("controlDict 花括号层级无效。")
    if depth != 0:
        raise ValueError("controlDict 花括号未闭合。")
    # Re-create matches against the complete string so their spans are absolute.
    absolute: List[re.Match[str]] = []
    depth = 0
    offset = 0
    for line in text.splitlines(keepends=True):
        code = line.split("//", 1)[0]
        if depth == 0:
            match = pattern.match(line)
            if match:
                absolute_match = re.compile(
                    rf"(?m)^(\s*{re.escape(key)}\s+)([^;]+)(;)"
                ).search(text, offset, offset + len(line))
                if absolute_match:
                    absolute.append(absolute_match)
        depth += code.count("{") - code.count("}")
        offset += len(line)
    return absolute


def _top_level_values(text: str, key: str) -> List[str]:
    return [match.group(2).strip() for match in _top_level_matches(text, key)]


def _detect_flow_model(case_dir: Path) -> Dict[str, Any]:
    for relative in ("constant/momentumTransport", "constant/turbulenceProperties"):
        path = case_dir / relative
        if not path.is_file() or path.is_symlink():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        match = re.search(r"(?m)^\s*simulationType\s+([^;]+);", text)
        if match:
            value = match.group(1).strip()
            normalised = value.lower()
            category = {
                "laminar": "laminar",
                "ras": "RAS",
                "les": "LES",
            }.get(normalised, value)
            return {"category": category, "source": relative}
    return {"category": "unknown", "source": ""}


def _format_number(value: Any) -> str:
    return f"{float(value):.12g}"

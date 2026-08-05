from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from statistics import median
from typing import Any, Dict, Iterable, List, Optional

from .agent_status import write_agent_status
from .codex_backend import CodexCliBackend, CodexInvocationError
from .force_coeffs import (
    collect_force_coeff_metrics,
    detect_force_coeffs_capability,
    ensure_force_coeffs,
)
from .guard import RunnerGuard
from .run_store import RunStore
from .storage import append_event, append_history, case_paths, now_iso

SCALAR_KEYS = ("deltaT", "adjustTimeStep", "maxCo", "maxDeltaT")
FATAL_MARKERS = (
    "FOAM FATAL",
    "Floating point exception",
    "Segmentation fault",
    "MPI_ABORT",
)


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
    if force_state.get("metrics"):
        metrics["force_coeffs"] = force_state["metrics"]
    control_path = case_dir / "system" / "controlDict"
    current = read_timestep_controls(control_path)
    mode = "verify" if pending else "review"
    human = _human_directive(fixed_max_co, fixed_delta_t)
    deterministic_risks = assess_risks(metrics, pending)
    review_id = str(uuid.uuid4())
    schema = Path(__file__).resolve().parents[2] / "schemas" / "timestep_result.schema.json"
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
        current_agent="coder",
        previous_agent="analyzer",
        waiting_for="coder 审核时间步修改建议",
        summary=analyzer["summary"],
        worker_pid=os.getpid(),
    )
    coder = _invoke_coder_approval(backend, case_dir, request, analyzer)
    write_agent_status(
        case_dir,
        task_id=review_id,
        run_id=run["run_id"],
        phase="processing_result",
        current_agent="coder",
        previous_agent="analyzer",
        waiting_for="编排器校验 coder 审核结果",
        summary="已收到 coder 的时间步修改审核结果。",
        worker_pid=os.getpid(),
    )
    coder.pop("_trace_commands", None)
    coder = validate_coder_approval(coder, analyzer)
    _record_agent_result(case_dir, review_id, run["run_id"], "coder", coder)
    if coder["status"] not in {"apply_approved", "rollback_approved"}:
        result["coder"] = coder
        append_timestep_record(case_dir, {**result, "timestamp": now_iso()})
        _publish_timestep_wait(case_dir, review_id, run["run_id"], "coder", coder)
        return result

    snapshot = apply_recommendation(case_dir, review_id, analyzer, pending)
    result.update(
        {
            "coder": coder,
            "applied": True,
            "snapshot": snapshot,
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
    _publish_timestep_wait(case_dir, review_id, run["run_id"], "coder", coder)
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
    candidates: List[Path] = []
    for path in (case_dir / "log").glob("*.log"):
        if not path.is_file() or path.is_symlink():
            continue
        sample = _tail_text(path, 512 * 1024)
        if "Courant Number" in sample and "Time =" in sample:
            candidates.append(path)
    if not candidates:
        raise ValueError("log/ 中未找到包含 Courant Number 和 Time 的活动求解日志。")
    return max(candidates, key=lambda item: item.stat().st_mtime_ns)


def parse_solver_log(
    path: Path, window_steps: int = 200, start_offset: Optional[int] = None
) -> Dict[str, Any]:
    text = _log_window(path, 16 * 1024 * 1024, start_offset)
    time_matches = list(re.finditer(r"(?m)^Time =\s*([^\s]+)", text))
    records: List[Dict[str, Any]] = []
    prefix = text[: time_matches[0].start()] if time_matches else text
    pending_co = _last_co(prefix)
    pending_dt = _last_float(prefix, r"(?m)^deltaT\s*=\s*([0-9.eE+-]+)")
    for index, match in enumerate(time_matches):
        try:
            simulation_time = float(match.group(1).rstrip("s"))
        except ValueError:
            continue
        block_end = (
            time_matches[index + 1].start()
            if index + 1 < len(time_matches)
            else len(text)
        )
        block = text[match.end() : block_end]
        # Foundation/OpenCFD transient solvers print Courant and deltaT immediately
        # before the Time line. Preserve that association instead of shifting the
        # controls to the preceding solved time step.
        co = pending_co
        delta_t = pending_dt
        residuals: Dict[str, float] = {}
        for variable, value in re.findall(
            r"Solving for\s+([^,]+),.*?Final residual\s*=\s*([0-9.eE+-]+)", block
        ):
            try:
                residuals[variable] = float(value)
            except ValueError:
                pass
        continuity = [
            float(value)
            for value in re.findall(r"global\s*=\s*([0-9.eE+-]+)", block)
            if _is_float(value)
        ]
        records.append(
            {
                "time": simulation_time,
                "delta_t": delta_t,
                "mean_co": co[0] if co else None,
                "max_co": co[1] if co else None,
                "max_final_residual": max(residuals.values()) if residuals else None,
                "final_residuals": residuals,
                "max_abs_global_continuity": max(map(abs, continuity), default=None),
                "pimple_iterations": len(re.findall(r"PIMPLE: Iteration", block)),
            }
        )
        pending_co = _last_co(block) or pending_co
        pending_dt = delta_t
    records = records[-window_steps:]
    if len(records) < 3:
        raise ValueError("求解日志中可解析的完整时间步少于 3 个，暂不允许调整。")
    max_cos = _numbers(record["max_co"] for record in records)
    delta_ts = _numbers(record["delta_t"] for record in records)
    residuals = _numbers(record["max_final_residual"] for record in records)
    continuity = _numbers(record["max_abs_global_continuity"] for record in records)
    residuals_by_field: Dict[str, List[float]] = {}
    for record in records:
        for field, value in record["final_residuals"].items():
            residuals_by_field.setdefault(field, []).append(value)
    fatal = [marker for marker in FATAL_MARKERS if marker.lower() in text.lower()]
    if re.search(r"(?i)(^|[^a-z])nan([^a-z]|$)", text):
        fatal.append("NaN")
    lagrangian = _lagrangian_metrics(text)
    return {
        "steps": len(records),
        "time_first": records[0]["time"],
        "time_last": records[-1]["time"],
        "delta_t_min": min(delta_ts) if delta_ts else None,
        "delta_t_median": median(delta_ts) if delta_ts else None,
        "delta_t_max": max(delta_ts) if delta_ts else None,
        "max_co_median": median(max_cos) if max_cos else None,
        "max_co_peak": max(max_cos) if max_cos else None,
        "residual_median": median(residuals) if residuals else None,
        "residual_trend_ratio": _trend_ratio(residuals),
        "field_residual_medians": {
            field: median(values) for field, values in sorted(residuals_by_field.items())
        },
        "continuity_peak": max(continuity) if continuity else None,
        "pimple_iterations_peak": max(record["pimple_iterations"] for record in records),
        "turbulence_bounding_warnings": len(
            re.findall(r"(?i)bounding\s+(?:k|omega|epsilon|nut)", text)
        ),
        "lagrangian": lagrangian,
        "fatal_markers": fatal,
        "log_size": path.stat().st_size,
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
        if not pending or not pending.get("snapshot"):
            raise ValueError("没有可用于回滚的时间步快照。")
        source = case_dir / pending["snapshot"]
        if not source.is_file() or source.is_symlink():
            raise ValueError("时间步回滚快照不存在或不安全。")
        snapshot = snapshots / f"{review_id}-before-rollback.controlDict"
        shutil.copy2(control, snapshot)
        _replace_control_dict(case_dir, source.read_text(encoding="utf-8"), review_id)
        return str(snapshot.relative_to(case_dir))
    snapshot = snapshots / f"{review_id}.controlDict"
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
    return result


def validate_coder_approval(
    coder: Dict[str, Any], recommendation: Dict[str, Any]
) -> Dict[str, Any]:
    expected = "rollback_approved" if recommendation["action"] == "rollback" else "apply_approved"
    if coder.get("status") != expected or coder.get("action") != recommendation["action"]:
        coder["status"] = "blocked"
        coder["summary"] = "coder 未确认 analyzer 的精确时间步动作，未修改 controlDict。"
        return coder
    for key in ("max_co", "delta_t"):
        if coder.get(key) != recommendation.get(key):
            coder["status"] = "blocked"
            coder["summary"] = "coder 返回值与 analyzer 建议不一致，未修改 controlDict。"
            return coder
    return coder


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
        }


def _invoke_coder_approval(
    backend: CodexCliBackend,
    case_dir: Path,
    request: Dict[str, Any],
    recommendation: Dict[str, Any],
) -> Dict[str, Any]:
    prompt = f"""
你是 OpenFOAM 工作流中的 coder。本轮只审核 analyzer 的时间步动作，禁止自行编辑任何文件、禁止运行求解器。
若动作及数值与限制一致，原样返回，并使用 status=apply_approved；回滚使用 rollback_approved。
不得改变 action、max_co 或 delta_t。输出严格匹配 schema。
请求：{json.dumps(request, ensure_ascii=False)}
建议：{json.dumps(recommendation, ensure_ascii=False)}
""".strip()
    guard = RunnerGuard(case_dir, [])
    guard.capture()
    try:
        result = backend.invoke("coder", case_dir, prompt)
    except (CodexInvocationError, OSError) as exc:
        return {
            "status": "blocked",
            "summary": str(exc),
            "action": recommendation["action"],
            "max_co": recommendation.get("max_co"),
            "delta_t": recommendation.get("delta_t"),
            "risk_level": recommendation["risk_level"],
            "evidence": [],
        }
    violations = guard.restore_violations()
    if violations:
        result["status"] = "blocked"
        result["summary"] = "coder 越权修改文件，编排器已回滚：" + ", ".join(violations)
    return result


def _record_agent_result(
    case_dir: Path,
    task_id: str,
    run_id: str,
    role: str,
    result: Dict[str, Any],
) -> None:
    destination = "coder" if role == "analyzer" and result["action"] != "keep" else "human"
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": run_id,
            "from": role,
            "to": destination,
            "kind": "timestep_review",
            "status": result["status"],
            "summary": result["summary"],
            "details": result.get("evidence", []),
            "files_changed": [],
            "commands": [],
            "log_files": [],
            "next_request": "",
            "run_command": "",
            "timeout_seconds": 0,
        },
    )
    append_history(
        case_dir,
        role,
        {
            "status": result["status"],
            "summary": result["summary"],
            "details": result.get("evidence", []),
            "files_changed": [],
            "commands": [],
            "log_files": [],
            "next_request": "",
            "run_command": "",
            "timeout_seconds": 0,
        },
    )


def _record_application(
    case_dir: Path,
    task_id: str,
    run_id: str,
    recommendation: Dict[str, Any],
    result: Dict[str, Any],
) -> None:
    rolled_back = recommendation["action"] == "rollback"
    summary = (
        "coder 已按 analyzer 的风险意见回滚 controlDict 时间步设置。"
        if rolled_back
        else "coder 审核通过，编排器已应用受限的 controlDict 时间步设置。"
    )
    files = ["system/controlDict", result["snapshot"]]
    payload = {
        "status": "rolled_back" if rolled_back else "applied",
        "summary": summary,
        "details": [
            f"action={recommendation['action']}",
            f"controls_before={json.dumps(result['controls_before'], ensure_ascii=False)}",
            f"controls_after={json.dumps(result['controls_after'], ensure_ascii=False)}",
        ],
        "files_changed": files,
        "commands": [],
        "log_files": [f"log/timestep-controlDict-{task_id}.log"],
        "next_request": "后台复查调整后的稳定性。" if not rolled_back else "继续使用回滚后的设置。",
        "run_command": "",
        "timeout_seconds": 0,
    }
    append_event(
        case_dir,
        {
            "task_id": task_id,
            "run_id": run_id,
            "from": "coder",
            "to": "timestep_verifier" if not rolled_back else "human",
            "kind": "timestep_rolled_back" if rolled_back else "timestep_applied",
            **payload,
        },
    )
    append_history(case_dir, "coder", payload)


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
    append_history(case_dir, "timestep_verifier", payload)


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
    append_history(case_dir, "orchestrator", payload)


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
    log = case_dir / "log" / f"timestep-controlDict-{review_id}.log"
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
) -> None:
    if fixed_max_co is not None and fixed_delta_t is not None:
        raise ValueError("固定 maxCo 与固定 deltaT 互斥。")
    if fixed_max_co is not None and fixed_max_co <= 0:
        raise ValueError("固定 maxCo 必须大于 0。")
    if fixed_delta_t is not None and fixed_delta_t <= 0:
        raise ValueError("固定 deltaT 必须大于 0。")
    if window_steps < 10 or verify_steps < 3 or verify_timeout < 0:
        raise ValueError("时间步窗口、验证步数或验证超时无效。")
    if not 0 < min_max_co <= max_max_co or max_increase_factor < 1:
        raise ValueError("maxCo 限制配置无效。")


def _tail_text(path: Path, limit: int) -> str:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - limit))
        return stream.read().decode("utf-8", errors="replace")


def _log_window(path: Path, limit: int, start_offset: Optional[int]) -> str:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        floor = 0 if start_offset is None or size < start_offset else start_offset
        stream.seek(max(floor, size - limit))
        return stream.read().decode("utf-8", errors="replace")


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


def _last_co(text: str) -> Optional[tuple[float, float]]:
    matches = re.findall(
        r"Courant Number mean:\s*([0-9.eE+-]+)\s+max:\s*([0-9.eE+-]+)", text
    )
    if not matches:
        return None
    try:
        return float(matches[-1][0]), float(matches[-1][1])
    except ValueError:
        return None


def _last_float(text: str, pattern: str) -> Optional[float]:
    matches = re.findall(pattern, text)
    if not matches:
        return None
    try:
        return float(matches[-1])
    except ValueError:
        return None


def _lagrangian_metrics(text: str) -> Dict[str, Any]:
    courant_pairs = re.findall(
        r"(?i)(?:Lagrangian|particle|parcel)\s+Courant Number\s+mean:\s*"
        r"([0-9.eE+-]+)\s+max:\s*([0-9.eE+-]+)",
        text,
    )
    courant_max = [float(pair[1]) for pair in courant_pairs if _is_float(pair[1])]
    parcel_counts = [
        float(value)
        for value in re.findall(
            r"(?i)(?:number of parcels|parcels in system)\s*[:=]\s*([0-9.eE+-]+)",
            text,
        )
        if _is_float(value)
    ]
    masses = [
        float(value)
        for value in re.findall(
            r"(?i)(?:mass in system|cloud mass)\s*[:=]\s*([0-9.eE+-]+)", text
        )
        if _is_float(value)
    ]
    markers = []
    for label, pattern in (
        ("lost_particle", r"(?i)\b(?:lost|abandon(?:ed)?)\s+(?:a\s+)?(?:particle|parcel)\b"),
        ("tracking_failure", r"(?i)\b(?:particle|parcel)\s+tracking\s+(?:failed|failure)\b"),
        ("max_tracking_attempts", r"(?i)maximum number of (?:tracking|track) (?:attempts|iterations)"),
    ):
        if re.search(pattern, text):
            markers.append(label)
    detected = bool(courant_pairs or parcel_counts or masses or markers)
    return {
        "detected": detected,
        "particle_courant_peak": max(courant_max) if courant_max else None,
        "parcel_count_first": parcel_counts[0] if parcel_counts else None,
        "parcel_count_last": parcel_counts[-1] if parcel_counts else None,
        "mass_first": masses[0] if masses else None,
        "mass_last": masses[-1] if masses else None,
        "tracking_failure_markers": markers,
        "note": (
            "出口逸出、捕集和注入必须按边界物理解释，不能仅凭 parcel 数量变化判错。"
            if detected
            else "未在当前日志窗口检测到拉格朗日颗粒指标。"
        ),
    }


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


def _is_float(value: str) -> bool:
    try:
        return math.isfinite(float(value))
    except ValueError:
        return False


def _numbers(values: Iterable[Any]) -> List[float]:
    result = []
    for value in values:
        if value is not None and math.isfinite(float(value)):
            result.append(float(value))
    return result


def _trend_ratio(values: List[float]) -> Optional[float]:
    if len(values) < 6:
        return None
    middle = len(values) // 2
    first = median(values[:middle])
    second = median(values[middle:])
    if first <= 0:
        return None
    return second / first


def _format_number(value: Any) -> str:
    return f"{float(value):.12g}"
